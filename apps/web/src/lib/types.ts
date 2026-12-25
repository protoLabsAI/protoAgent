export type MissingFolder = { name: string; path: string };

export type RuntimeStatus = {
  missing_folders?: MissingFolder[];
  missing_folders_warning?: string | null;
  setup_complete: boolean;
  /** The agent's public URL (`A2A_PUBLIC_URL`), or "" — where its absolute media links point. */
  public_url?: string;
  graph_loaded: boolean;
  /** Signed-out native OAuth provider (#2458 → #2513): setup is complete but the
   *  graph can't build until the operator reconnects. The console treats this as a
   *  first-class ready state — no boot gate, a reconnect banner, composer gated —
   *  never as a broken startup. `message` is server-authored and user-facing. */
  graph_auth_error?: null | {
    provider: string;
    message: string;
    relogin?: string;
  };
  /** Whether a usable model is configured (#4566). False in "Explore without a model":
   *  setup is complete but no connection/key is set, so the graph stays uncompiled yet the
   *  console still opens. Recomputed each poll — saving a model in Settings ▸ Model flips it
   *  to true (and the graph compiles) with no restart. */
  // Older servers omit this flag and are treated as configured.
  model_configured?: boolean;
  /** Resolved per-agent starters. Omitted by older servers; an empty list disables them. */
  starter_prompts?: { label: string; prompt: string; note?: string }[];
  /** App version (pyproject [project].version; the frozen desktop sidecar reports
   *  its bundled version — #894). Surfaced in Settings ▸ Global ▸ Overview. */
  version?: string;
  project: {
    path: string;
    allowed_dirs?: string[];
  };
  /** Which brain drives a turn (ADR 0033): "native" = the LangGraph loop, or
   *  "acp:<agent>" = an external coding agent. The console reads this to label the
   *  active runtime instead of the gateway model and to flag that protoAgent
   *  skills/commands don't apply in coding-agent mode. */
  agent_runtime?: string;
  model: null | {
    provider: string;
    name: string;
    api_base: string;
    api_key_configured: boolean;
    temperature: number | null;
    max_tokens: number | null;
    max_iterations: number | null;
    /** Model accepts native image input (model.vision) — chat sends attached
     *  images straight to the model instead of through the extraction pipeline. */
    vision?: boolean;
    /** A vision model is configured to describe images for a text-only chat model
     *  (knowledge.image_describe_model, #1381) — images route through the describe
     *  pipeline instead of erroring. */
    image_describe?: boolean;
  };
  identity: null | {
    name: string;
    operator: string;
    org?: string;
  };
  middleware: Record<string, boolean>;
  knowledge: {
    enabled: boolean;
    // "ready" (store built) · "initializing" (flag on, store still warming up during
    // boot/recompile) · "disabled" (flag off). Optional for older backends.
    status?: "ready" | "initializing" | "disabled";
    configured_path: string | null;
    resolved_path: string | null;
    top_k?: number | null;
  };
  scheduler: {
    enabled: boolean;
    backend: string;
  };
  cache_warmer: {
    enabled: boolean;
    loaded: boolean;
    interval_seconds?: number | null;
  };
  /** The code pane toolset (ADR 0112, `filesystem.code_pane`, default off). The console
   *  shows the Code surface, the "Open files in ▸ protoAgent" choice and pane-routed file
   *  links only while this is on; absent (a server older than the toggle) reads as off. */
  code_pane?: { enabled: boolean };
  /** `filesystem.editor_command` names a host editor — the console's last-resort "Open in
   *  editor" (POST /api/fs/open-in-editor). Never the command itself; absent = false. */
  editor_command_configured?: boolean;
  storage?: {
    knowledge_bytes?: number | null;
    telemetry_bytes?: number | null;
    checkpoint_bytes?: number | null;
    skills_bytes?: number | null;
    telemetry_retention_days?: number | null;
  };
  /** User-facing operational alerts (e.g. a live co-located instance sharing
   *  this data root, #706) — the shell banners them under the topbar. */
  warnings?: string[];
  /** Structured setup gaps (bd-ai7x) — the typed projection that sits BESIDE
   *  `warnings[]`. Each entry is an active gap a plugin reported via
   *  `report_setup_gap`: its plugin id, the gap key, a display label, the
   *  operator-facing message, and any bounded, server-validated declarative
   *  remediation actions. The setup-gap store's stable (plugin, key) ordering is
   *  preserved, so the console needn't parse `warnings[]`; absent/`[]` when there
   *  are no gaps. `warnings[]` remains the legacy string projection indefinitely —
   *  existing callers that read it are unaffected. */
  setup_gaps?: SetupGap[];
  /** Stable per-data-root uid — the TenantGuard keys per-origin client state on it
   *  (a different backend reusing this address must not render this one's chats). */
  instance_uid?: string;
  skills?: {
    enabled: boolean;
    count: number;
    top_k?: number | null;
  };
  mcp?: {
    enabled: boolean;
    // tier (ADR 0041): "commons" (box-shared) · "private" (this agent) · "managed"
    // (plugin-contributed) · null. Present only when the agent is layered; drives the
    // console's tier badge + share/unshare.
    servers: { name: string; transport: string; tool_count: number; tier?: "commons" | "private" | "managed" | null }[];
    tool_count: number;
  };
  plugins?: {
    id: string;
    name: string;
    version?: string;
    enabled: boolean;
    loaded: boolean;
    // Core runtime infrastructure (e.g. the delegate registry): always loaded, can't
    // be disabled, and hidden from the Plugins management list (its config lives in the
    // core Workspace settings, not the Plugins panel).
    builtin?: boolean;
    tools: string[];
    skills: number;
    error?: string;
    // Required-config gate (#1719): the plugin loaded but a `required: true` setting
    // is still blank — its tools return a "needs setup" notice until it's configured.
    incomplete?: boolean;
    needs_config?: { key: string; label: string }[];
    // Declared pip deps the plugin can't import anywhere (#3450). The loader computes
    // this for every plugin it loads, BUNDLED ones included — which /api/plugins/installed
    // can't, since it enumerates the live plugins dir. Absent on older backends.
    deps_missing?: string[];
    // Ordered Configure-dialog registry (#3179/#3180). A path marks a
    // plugin-owned sandbox tab; pathless descriptors organize schema fields.
    settings_tabs?: PluginSettingsTabDescriptor[];
    // Console surfaces (ADR 0026): rail views the plugin contributes.
    views?: PluginView[];
    // Declarative command-palette entries (ADR 0057 §3). Already enable-gated
    // server-side: `loader.py` emits `[]` for a plugin that isn't enabled, so a
    // disabled plugin contributes no rows at all.
    commands?: PluginCommand[];
  }[];
};

// A server-validated, declarative remediation action attached to a setup gap
// (#3389). DATA, never behavior: `kind` is a CLOSED vocabulary the console maps to
// a known "fix this" affordance — a plugin string is never turned into a URL, HTML,
// or a callback. `target` is an identifier (the reporting plugin's id for
// `plugin_config`, or a settings-section slug for `global_settings`), never a URL.
// `plugin_setup` carries a `step` — an identifier naming a setup step the reporting
// plugin registered — which the console POSTs to /api/plugin-setup/<plugin>/<step>.
// `label`/`fields` are bounded plain text. The host sanitizes all of this on the way
// in (graph/plugins/setup_gaps.py), so anything unrecognized/unsafe is already gone.
export type SetupGapAction = {
  // `install_deps` (target forced to the reporting plugin) is the loader's missing-packages
  // gap: its button POSTs /api/plugins/install-deps for THIS gap's plugin — the same route
  // as the Plugins row's Install deps. `install_node` is the loader's unmet
  // `requires_runtimes` gap: its button POSTs /api/runtime/node/install (ADR 0085).
  // `install_python` POSTs /api/plugins/install-python for the reporting plugin's venv.
  kind: "plugin_config" | "global_settings" | "plugin_setup" | "install_deps" | "install_node" | "install_python";
  target?: string;
  step?: string;
  label?: string;
  fields?: string[];
};

// One active plugin-reported setup gap in the runtime-status structured projection
// (bd-ai7x): a plugin is installed and enabled but can't do its job until the
// operator fixes something. `actions` is omitted when the gap carries none.
export type SetupGap = {
  plugin: string;
  key: string;
  label: string;
  message: string;
  actions?: SetupGapAction[];
};

export type PluginSettingsTabDescriptor = {
  id: string;
  label: string;
  path?: string;
  // Live save model (settings-ux C2, #4489): the tab's schema fields save on change
  // with an inline "Saved" and no Save & apply bar. Only "live" is honored by the
  // manifest parser; absent → today's save-then-apply. Path-backed tabs are always
  // live regardless (the plugin page owns its own writes), so this is read only for
  // schema tabs.
  apply?: "live";
};

// A plugin-contributed console surface (ADR 0026): a rail icon opening an iframe
// of `path` (served by the plugin), with optional sub-tabs.
export type PluginView = {
  id: string;
  label: string;
  icon?: string; // a lucide-react icon name
  path: string;
  // The console surface key (`plugin:<pluginId>:<viewId>`) — stamped on by App when it
  // builds the view list from runtime status. The view host needs it to report per-view
  // state upward (a `background: true` subscribe → the ui store, #1640). Optional:
  // absent on raw manifest-shaped views that never passed through App's mapping.
  key?: string;
  // A deep link's forwarded query (`?plugin=…&vp=<query>`, lib/viewDeepLink.ts), stamped on by
  // App for the view the link opened. The host appends it to the frame src (also a tab's), so
  // the plugin page reads it from its own `location.search`. Normalised query data, never a path.
  deepLinkQuery?: string;
  tabs?: { id: string; label: string; path: string }[];
  // "rail" (default) = a left-rail surface; "right" = a right-sidebar panel
  // alongside Notes/Tasks/Goals/Schedule (ADR 0026); "bottom" = the bottom dock.
  placement?: "rail" | "right" | "bottom";
  // Claim a core surface slot instead of adding a rail icon (ADR 0045). A view with
  // slot:"chat" REPLACES the built-in chat panel — it renders under the core "chat"
  // rail id, stays mounted for the app's lifetime (streaming continuity, #613), and
  // does not get its own rail entry. First enabled claimant wins.
  slot?: "chat";
  // ADR 0057 — opt this view into the command palette as an INLINE morph target: its
  // palette command expands the plugin's iframe in the palette body (themed/authed via the
  // same handshake) instead of navigating to its rail. `"inline"` reuses this view's
  // `path`; `{ path }` ships a DISTINCT page for the palette (e.g. a tighter quick
  // editor) vs the full rail panel — so a plugin can ship separate panel/palette views.
  // Passes through `_parse_views` verbatim (it keeps the whole view dict) — manifest-only.
  palette?: "inline" | { path?: string };
  // Render this view as a UTILITY-BAR WIDGET (2026-06 IA pass): a bottom-left pill that
  // shows a hover info popover and opens the view's iframe in a DIALOG on click, instead of
  // adding a rail surface. `true` uses the label as the hover info; `{ info }` sets custom
  // hover text. Like `palette`, it rides through `_parse_views` verbatim — manifest-only.
  utility?: boolean | { info?: string };
  // Owning plugin's load state, stamped on by App so the view host can surface a real,
  // actionable error (loaded=false ⇒ the view route isn't serving — missing env / bad
  // deps / mount race; `pluginError` is the loader's exact diagnostic) instead of a
  // blank panel. Optional: present only for runtime-status-sourced views.
  pluginLoaded?: boolean;
  pluginError?: string;
};

// A plugin-declared command-palette entry (ADR 0057 §3) — DATA, never code. The plugin
// bundle never enters the console; `pluginPaletteCommands.ts` is the single trusted
// adapter that compiles one of these into a `run(ctx)`, which is the whole trust model.
//
// Every field arrives ALREADY validated by `_parse_commands` (graph/plugins/manifest.py):
// a safe id, a non-empty title, a route confined to `/api/plugins/<id>/…`, an emit topic
// forced into the plugin's own event namespace, a `view` this manifest declares, and a
// `command` chain proven to terminate inside this same list. The console mirrors those
// checks anyway rather than trusting the payload — a stale runtime status, a parser
// regression or a hand-edited response must not become an authenticated write.
export type PluginCommand = {
  // Namespaced by the adapter into the palette row id `plugin:<pluginId>:<id>`.
  id: string;
  // The palette row's label.
  title: string;
  // Muted trailing text on the row.
  hint?: string;
  // A lucide-react icon name, exactly like `PluginView.icon`.
  icon?: string;
  // Palette section header. Defaults to "Plugins" — the plugin's other palette presence
  // (its view rows) — rather than the generic "Commands" bucket.
  group?: string;
  keywords?: string[];
  // What running the row does. Absent when the entry declared only a `provider`.
  action?: PluginCommandAction;
  // Live-search rows: the console would query `route` as the operator types and turn each
  // result into a command running `result_action`. Parsed + shipped by the backend; the
  // console adapter does NOT compile providers yet (ADR 0057 §8 leaves the per-query
  // timeout/cancel + result-cap budget open), so a provider-only entry contributes no row.
  provider?: { route: string; result_action: PluginCommandAction };
};

// The closed action vocabulary `_parse_commands` emits — ADR 0057 §4's dispatch table.
// Kept in lock-step with `_COMMAND_ACTIONS` (graph/plugins/manifest.py): implementing an
// action the parser rejects would be dead code, and accepting one it never emits would be
// a second, unvalidated dispatch path.
export type PluginCommandAction =
  // Navigate to one of this plugin's own rail views (`plugin:<pluginId>:<view>`).
  | { type: "navigate"; view: string }
  // Morph the palette body into that view's iframe. The backend normalizes `inline` ON —
  // there is no non-inline `open_view` (`navigate` is that half).
  | { type: "open_view"; view: string; inline?: boolean }
  // An authenticated call to `/api/plugins/<pluginId>/<route>`.
  | { type: "tool"; route: string; method: string }
  // Publish on the plugin's own event namespace (ADR 0039).
  | { type: "emit"; topic: string; data?: Record<string, unknown> }
  // Run another command THIS manifest declares.
  | { type: "command"; command: string };

// A git-installed plugin (ADR 0027) — a plugins.lock entry enriched with its
// manifest + enabled state for the console Plugins panel.
export type InstalledPlugin = {
  id: string;
  source_url: string;
  requested_ref: string;
  resolved_sha: string;
  installed_at?: string;
  by?: string;
  present: boolean;
  // false = on disk but not in plugins.lock (a local/dev copy) — no source_url/SHA,
  // so it can't be update-checked or re-synced. Disk is the source of truth, so it's
  // still listed (and enabled/loaded normally); it just isn't update-tracked.
  tracked?: boolean;
  enabled: boolean;
  // Required-config gate (#1719) — merged from the loader meta: true when the plugin
  // loaded but a `required: true` setting is blank, with the fields still needed.
  incomplete?: boolean;
  needs_config?: { key: string; label: string }[];
  // Declared requires_pip entries missing from the runtime — drives the one-click
  // "Install deps" action (POST /api/plugins/install-deps).
  deps_missing?: string[];
  // Bundle provenance (ADR 0040): present when this plugin was installed BY a bundle —
  // joined server-side from the lock's bundles[] registry. `name` may be empty on locks
  // written before it was persisted; fall back to `id`.
  bundle?: { id: string; name?: string; url?: string };
  // The plugin now ships with protoAgent and its bundled copy `supersedes` the repo this
  // copy was installed from: the installed copy is ignored (the bundled one runs, at
  // `bundled_version`). Uninstall removes only that copy.
  superseded?: boolean;
  bundled_version?: string;
  // Whether this lock row has files of its own. `present` answers "is the plugin there"
  // (a superseded row, or a bundled plugin's wheel-deps pin, is present via the bundled
  // copy even with nothing on disk) — so a row is never shown as "missing on disk, run
  // Sync" when sync can't fetch anything. This is the disk truth behind that.
  copy_on_disk?: boolean;
  // Describes the copy that RUNS (for a superseded row, the bundled one).
  manifest?: {
    name: string;
    version: string;
    description: string;
    repository?: string;
    homepage?: string;
    capabilities?: Record<string, unknown>;
    requires_env?: string[];
    requires_pip?: string[];
    views?: string[];
    settings_tabs?: PluginSettingsTabDescriptor[];
    secrets?: string[];
  };
};

// A fenced filesystem root (ADR 0007) — one entry of `filesystem.projects`.
// One row from the server-side directory browser (GET /api/fs/browse). `path` is
// absolute — it's handed straight back as the saved setting.
export type BrowseEntry = { name: string; path: string; kind: "dir" | "file" };
export type BrowseListing = {
  path: string;
  parent: string | null;
  entries: BrowseEntry[];
  // The listing hit the server's cap. Surfaced rather than swallowed — a silently
  // truncated list reads as "that's everything", which is how you conclude a folder
  // isn't there when it is.
  truncated?: boolean;
  roots: { label: string; path: string }[];
};

// `exists` is READ-ONLY liveness from GET /api/settings/filesystem-projects: a root whose
// folder is gone is unreachable (its tool calls say "folder is missing") until it's back;
// the other folders keep working (#3643). Absent on rows the editor is composing.
export type FsProject = { name?: string; path: string; write: boolean; exists?: boolean };

// The ADR 0095 managed-projects registry (GET /api/projects). Registration is still a
// YAML edit; only `write` is editable from the console (PATCH /api/projects/{name},
// projectBoard-plugin#783). `fenced` says whether THIS entry feeds the live fs fence:
// false when it opts out with `fs: false`, and false for every row when explicit
// Work folders shadow the registry wholesale (see ManagedProjects.fence_source).
export type ManagedProject = {
  name: string;
  path: string;
  github?: string;
  default_branch?: string;
  write?: boolean;
  no_delete?: boolean;
  fs?: boolean;
  exists?: boolean;
  fenced?: boolean;
};

// `fence_source` = who actually feeds the fs fence right now. "explicit" means
// `filesystem.projects` is set and the registry below is driving NOTHING — the one
// state worth shouting about, since declared-but-not-enforced is exactly the drift
// ADR 0095 exists to kill.
export type ManagedProjects = {
  enabled: boolean;
  // "unbound" = the registry has entries but none feeds the fence (all `fs: false`, or
  // every folder missing), so the fs tools can reach nothing (#2251, #3643). Distinct from
  // "registry" precisely because that case must not look like it's working.
  fence_source: "explicit" | "registry" | "workspace_default" | "disabled" | "unbound";
  projects: ManagedProject[];
};

// An entry in the official-plugin directory (GET /api/plugins/catalog, ADR 0059),
// merged with install state. `repo` is the install URL — one-click install runs
// `plugin install <repo>`. `bundled` = a built-in still shipped with the host (not
// separately installable); `installed` = present in the live plugins dir.
export type CatalogPlugin = {
  id: string;
  name: string;
  tagline?: string;
  category?: string;
  official?: boolean;
  repo: string;
  // What the plugin contributes (tool / skill / view / …) and its docs — the same as the
  // website card (#2910). Optional: a fork's own plugin-catalog.json may omit both.
  adds?: string[];
  docs?: string;
  bundled: boolean;
  installed: boolean;
  // The loader's on/off for the copy that runs, bundled or installed.
  enabled: boolean;
  // Which bundled plugins' `enables:` turned this one on (#3450: cowork turns execute_code on).
  // Empty when it's on by its own default or the operator's choice. Absent on older backends.
  enabled_by?: string[];
};

// A value the operator must supply before a catalog server is added — a filesystem
// path, an API token. `secret` renders a password field; the value is substituted
// into the `${key}` placeholders in the entry's template.
export type McpCatalogInput = {
  key: string;
  label: string;
  placeholder?: string;
  secret?: boolean;
  required?: boolean;
};

// A plugin config key a bundle asks the operator to fill at create time (#2934) —
// the `config_inputs:` block of protoagent.bundle.yaml, same shape as an MCP catalog
// input plus a `type` that picks the widget: string/path → text, delegate → dropdown
// of configured ACP delegates, boolean → toggle. `key` is the dotted config path the
// install writes the answer to; `default` fills an absent key when the operator skips.
export type BundleConfigInputType = "string" | "path" | "delegate" | "boolean";
export type BundleConfigInput = {
  key: string;
  label: string;
  // Optional one-line explanation rendered under the field, so `label` can stay a short
  // name. Absent on older hosts/bundles — a long legacy `label` still renders as-is.
  help?: string;
  type?: BundleConfigInputType;
  // `type: path` only: a list of folders, answered as one "\n"-joined string.
  multiple?: boolean;
  required?: boolean;
  default?: string | boolean;
};

// An entry in the curated common-MCP-servers directory (GET /api/mcp/catalog).
// `template` is a partial mcp.servers config with `${input}` placeholders; filling
// the `inputs` and substituting yields the entry POSTed to /api/mcp/servers.
// `installed` = a server with this name is already configured.
export type McpCatalogEntry = {
  id: string;
  name: string;
  category?: string;
  tagline?: string;
  docs?: string;
  requires?: string;
  official?: boolean;
  template: Record<string, unknown>;
  inputs?: McpCatalogInput[];
  installed?: boolean;
};

// Per-plugin update status (GET /api/plugins/updates, ADR 0027). The backend
// TTL-caches these — a *pinned* plugin (its requested_ref is a full SHA) skips
// the network; the rest ls-remote their ref. `behind` ⇒ the recorded
// `current_sha` lags `latest_sha`; a per-entry `error` is non-fatal (the check
// failed, the row stays usable). `latest_sha` is null when pinned or on error.
// `latest_ref` is set when a release-tag pin has a NEWER semver tag to move to
// (the update installs that tag); null for branch refs / moved-tag cases.
export type PluginUpdate = {
  id: string;
  behind: boolean;
  pinned: boolean;
  current_sha: string;
  latest_sha: string | null;
  latest_ref?: string | null;
  error?: string | null;
};

// The summary returned right after installing (the review card).
// One Python package a just-installed plugin still needs on THIS machine (marker-excluded
// deps never appear): `spec` is the exact PEP 508 requirement pip is handed — what the
// operator consents to — and `name` the clean dist name to show.
export type PluginDepSpec = { name: string; spec: string; optional: boolean };

// The install response's `deps_needed[]` entry (operator_api/plugin_routes.py `_deps_needed`):
// a just-installed plugin with packages missing here, where its code came from, and the
// environment POST /api/plugins/install-deps would write into.
export type PluginDepsNeeded = {
  id: string;
  name: string;
  source: string;
  target: string;
  deps: PluginDepSpec[];
};

export type PluginInstallSummary = {
  id: string;
  name: string;
  version: string;
  description: string;
  resolved_sha: string;
  source_url: string;
  requires_pip: string[];
  capabilities: Record<string, unknown>;
  contributes: { views: string[]; secrets: string[] };
};

export type SlashCommand = {
  name: string;
  description: string;
  usage?: string;
  // What the token dispatches to (server-resolved: "workflow" | "subagent" | "skill" |
  // "plugin_command"…) — shown as a badge in the composer palette so the operator knows
  // what kind of thing /name runs (#1660). Client-registered commands carry none.
  kind?: string;
};

export type SettingsField = {
  role?: string;
  subhead?: string;
  inherits?: string;
  legacy_fallbacks?: string[];
  key: string;
  label: string;
  // "text" = a scalar multiline string (#964), rendered as a textarea but saved like "string".
  // "path" = a filesystem path: same string value, rendered with a Browse… picker over the
  // SERVER's filesystem (the console often configures a machine it isn't running on).
  type: "string" | "text" | "number" | "bool" | "select" | "string_list" | "model_chain" | "dict" | "secret" | "path";
  // Whether a "path" field ends on a folder or a file. Emitted for every field; only read
  // when type is "path".
  path_kind?: "dir" | "file";
  // A "path" field that holds SEVERAL paths: render one row per path (Browse… each, plus
  // Add/Remove). The value is still ONE string, the rows joined with "\n". Absent from
  // older cores → the single picker, which edits the same string.
  multiple?: boolean;
  section: string;
  description?: string;
  // Technical detail (config keys, file names, ADR numbers) shown behind an Info button,
  // not as visible text. Absent when the field has none (and from older cores).
  info?: string;
  restart: boolean;
  options: string[];
  // Plain-language text for a "select" field's options ({stored value: visible text}).
  // The saved value is still the option itself; an option with no entry — or a core
  // that predates this key — shows its raw value.
  option_labels?: Record<string, string>;
  // Where `options` come from: "models" / "models+acp" → the gateway's model list. The Model
  // settings "Get models" action (#1386) merges a freshly-probed list into these fields.
  options_source?: string;
  default?: unknown;
  value?: unknown; // absent for secrets
  is_set?: boolean; // secrets only
  minimum?: number;
  maximum?: number;
  // #963 — conditional visibility: hide this field until a sibling field's current
  // form value satisfies the predicate. `key` is the sibling's full dotted key.
  // {equals}: strict equality · {in}: membership · neither: sibling is truthy.
  depends_on?: { key: string; equals?: unknown; in?: unknown[] };
  // Cascade layer this field's shared default lives at (ADR 0047): "agent" (the
  // per-agent leaf) or "host" (the box-shared host-config.yaml). Where the
  // Settings UI writes a "save to default" edit.
  scope: "agent" | "host";
  // Which cascade layer the live value came from: set in the agent leaf, inherited
  // from the host file, or the App (dataclass) default. Drives the
  // inherited-vs-overridden badge + the "reset to inherited" affordance.
  source: "agent" | "host" | "default";
  // What an empty field shows in its input (#5812): the effect of leaving it blank.
  placeholder?: string;
  // The machine's value for this key, when the box-shared host file sets it (#5812) —
  // so an agent that sets its own can say what the machine uses. Never sent for secrets.
  host_value?: unknown;
  // Host console only (#5812): the fleet members whose own config sets this host-scoped key.
  set_by_agents?: string[];
};

export type SettingsGroup = {
  section: string;
  category?: string;
  fields: SettingsField[];
  test?: { endpoint: string };  // ADR 0029 — generic "Test connection" button
  // The owning plugin id for a plugin-contributed group (ADR 0059) — lets the
  // Plugins surface fold this group into that plugin's Installed row.
  plugin_id?: string;
  guide_url?: string;  // ADR 0059 — optional setup-guide link rendered next to the group
  // Manifest-declared Configure tab (#3179). `order` is the descriptor's position
  // in settings_tabs; groups without it stay in the implicit Configuration tab.
  settings_tab?: { id: string; label: string; order: number };
};

// External secrets manager (ADR 0080) — GET /api/secrets/status + POST /api/secrets/sync.
// Names only, never secret values; `vars` are the env vars the hydrator currently owns.
export type SecretsStatus = {
  enabled: boolean;
  provider: string;
  host: string;
  project_id: string;
  environment: string;
  path: string;
  ok: boolean;
  error: string;
  error_kind: string;
  fetched_at: string;
  applied: number;
  shadowed: string[];
  refresh_seconds: number;
  vars: string[];
};

// POST /api/secrets/test — fetch-only connection probe; applies nothing.
export type SecretsTestResult = {
  ok: boolean;
  error: string;
  error_kind: string;
  count: number;
  names: string[];
};

// POST /api/secrets/test body — the unsaved form values to probe with (#4702). Field
// names are the server's SecretsTestRequest (operator_api/secrets_routes.py); every field
// is optional and any omitted/blank one falls back to the saved config.
export type SecretsTestOverrides = {
  provider?: string;
  host?: string;
  project_id?: string;
  environment?: string;
  path?: string;
  recursive?: boolean;
  client_id?: string;
  client_secret?: string;
  timeout_seconds?: number;
};

export type WorkflowSummary = {
  name: string;
  description: string;
  inputs: { name: string; required: boolean; default?: unknown; type?: string; description?: string }[];
  steps: { id: string; subagent: string; depends_on: string[]; gate?: string }[];
  /** Where the recipe loads from: shipped with the plugin, or saved in the instance's
   *  workflows directory. Older servers omit it. */
  source?: "bundled" | "saved";
  /** A saved recipe that shadows a bundled one of the same name. */
  overrides_bundled?: boolean;
  /** The distinct step kinds the recipe uses (e.g. `subagent`), sorted. */
  kinds?: string[];
};

// The FULL recipe document (GET /{name}/recipe) — what the builder loads to EDIT:
// prompts, output template, gates. `/list` is the summary shape above.
export type WorkflowRecipe = {
  name: string;
  description?: string;
  version?: number;
  inputs?: { name: string; required?: boolean; default?: unknown; type?: string; description?: string }[];
  steps: {
    id: string;
    subagent: string;
    prompt: string;
    depends_on?: string[] | string;
    gate?: string;
    timeout?: number;
    kind?: "subagent" | "code" | "condition";
    code?: string;
    inputs?: Record<string, string>;
    expr?: string;
    outputs?: { name: string; type: "text" | "json" }[];
    when?: { step: string; is: boolean };
    /** Builder canvas position — unmanaged authoring metadata, engine-inert. */
    ui?: { x: number; y: number };
  }[];
  output?: string;
  max_concurrency?: number;
};

// `cancelled`: stopped from outside (its turn ended, the server shut it down) — not a failure (#3957).
export type WorkflowRunStatus = "running" | "done" | "failed" | "paused" | "cancelled";

export type WorkflowStepMeta = {
  status?: "running" | "done" | "failed" | "cancelled" | "skipped";
  started_at?: string;
  finished_at?: string;
  seconds?: number;
};

// One run's durable record (GET /runs/{run_id}) — the Studio polls this while a
// detached run executes (POST /{name}/start) and reads it back as history. `steps`
// is the recipe's graph at start time, so the timeline renders even after the
// recipe is edited or deleted.
export type WorkflowRunRecord = {
  run_id: string;
  recipe_name: string;
  inputs: Record<string, unknown>;
  steps: (Partial<WorkflowRecipe["steps"][number]> & { id: string; subagent: string; depends_on: string[] })[];
  step_outputs: Record<string, string>;
  step_meta: Record<string, WorkflowStepMeta>;
  status: WorkflowRunStatus;
  pending_step: string | null;
  created_at?: string;
  updated_at?: string;
  output?: string;
  failed?: string[];
  degraded?: string[];
  skipped?: string[];
  // Named values a step's declared `outputs` produced (step id → output name → value).
  step_structured_outputs?: Record<string, Record<string, unknown>>;
  // Why a run that never returned its envelope failed (e.g. its turn stalled, #3940).
  error?: string;
};

// History summaries (GET /runs/all) — every recorded run, newest first.
export type WorkflowRunSummary = {
  run_id: string;
  recipe_name: string;
  status: WorkflowRunStatus;
  pending_step?: string | null;
  created_at?: string;
  updated_at?: string;
  steps_total: number;
  steps_done: number;
  failed: string[];
};

export type WorkflowRunResult = {
  output: string;
  steps: Record<string, string>;
  failed: string[];
  // Present on a run that reached a `gate: human` step (F2/F3): the run parked
  // instead of finishing. `run_id` identifies the durable, resumable record.
  run_id?: string;
  paused?: boolean;
  paused_step?: string;
};

// A workflow run parked at a `gate: human` step, awaiting operator approval (F3).
// GET /api/plugins/workflows/runs returns these — the console's "Pending Gates" queue.
// `prompt` is the parked step's RENDERED prompt (inputs + prior outputs substituted),
// so the card shows what will actually run — never raw `{{...}}` template syntax.
export type WorkflowPausedRun = {
  run_id: string;
  recipe_name: string;
  paused_step: string;
  prompt: string;
  step_outputs: Record<string, string>;
  inputs: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
};

export type InboxItem = {
  id: number;
  created_at: string;
  priority: "now" | "next" | "later";
  source: string | null;
  text: string;
  dedup_key: string | null;
  delivered_at: string | null;
  /** When the item entered the queue it is still waiting in (null once delivered). */
  queued_since?: string | null;
  /** Automatic delivery retries so far (the retry-when-free passes). */
  attempts?: number;
  /** The item genuinely needs the operator (an operator-class block page) — the ONLY
   *  thing that may surface it as a Needs-you alert; a late delivery never alerts.
   *  Server-derived: a declared flag OR a known operator-class source. */
  needs_human?: boolean;
  /** The automatic retry budget is spent: the retry-when-free passes will no longer
   *  pick this page up, so the feed must not promise "runs when the agent is free". */
  retries_exhausted?: boolean;
};

export type ActivityMessage = { role: "user" | "assistant"; content: string };

// One provenance feed entry (ADR 0022): an agent-initiated turn + what triggered it.
export type ActivityEntry = {
  id: number;
  created_at: string;
  origin: string;        // scheduler | inbox | webhook | a2a | operator
  trigger: string;       // job id / inbox source (human label), may be ""
  priority: string;      // inbox tier when applicable, else ""
  state: string;
  text: string;          // the agent's RESPONSE
  task_id: string;
  /** The triggering input text this turn is a response to (scheduled prompt / inbound
   *  message / webhook body), truncated. Shown as "in response to …" (#1375). */
  stimulus?: string;
  /** The inbox item this turn drains, when one did — joins a queued item to its
   *  result in the Feed (docs/design/feed.md §3). */
  inbox_id?: number | null;
};

export type ActivityHistory = {
  context_id: string;
  entries: ActivityEntry[];
  messages: ActivityMessage[];
};

export type GoalState = {
  session_id: string;
  condition: string;
  status: string;
  verifier?: { type?: string } & Record<string, unknown>;
  // Completion contract (ADR 0073) — a structured layer OVER the verifier that shapes
  // each drive-turn continuation prompt (the verifier still decides DONE). All optional;
  // absent on contract-less goals. Part 2's goal-creation form sets these; the GoalsPanel
  // can surface them.
  outcome?: string; // the single required end-state (human summary; defaults to condition)
  constraints?: string[]; // invariants that must NOT change/regress
  boundaries?: string[]; // files/dirs/systems in scope
  stop_when?: string; // condition under which the agent pauses and asks the operator
  iteration?: number;
  max_iterations?: number;
  // Per-goal patience (ADR 0030 D4): consecutive no-progress checks vs the limit that
  // finishes the goal `unachievable`. The drawer shows "stalled N/limit" when streak > 0.
  no_progress_streak?: number;
  no_progress_limit?: number | null;
  fresh_context?: boolean; // Ralph loop: each continuation starts a clean thread
  abandon_reason?: string; // set by the agent's abandon_goal tool; drives a terminal "unachievable"
  last_reason?: string;
  last_evidence?: string;
  history?: GoalEvent[]; // per-iteration verifier trail (the drive-loop timeline), oldest→newest
  started_at?: number;
  finished_at?: number | null; // terminal time (epoch seconds); set alongside a terminal status
};

// One entry in a goal's drive-loop timeline (GoalState.history) — the verifier's verdict on
// a single iteration. `status` is "continue" for an ongoing turn or the terminal status
// (achieved / exhausted / unachievable) on the last one.
export type GoalEvent = {
  iteration: number;
  at?: number; // epoch seconds
  status: string;
  reason?: string;
  evidence?: string;
};

// A passive watch (ADR 0067) — a verifier-only objective polled out-of-band. Unlike a goal
// (driven via a bounded continuation loop, one per session), you can hold MANY watches at
// once, keyed by their own `id`. Mirrors the backend `Watch` (graph/watches/types.py).
export type WatchState = {
  id: string;
  condition: string;
  status: string; // active | met | expired | cleared
  verifier?: { type?: string } & Record<string, unknown>;
  interval_s?: number | null; // per-watch cadence override; null → config watch_interval
  deadline?: number | null; // epoch seconds; past → expired
  stall_after?: number | null; // N unchanged checks → on_stalled
  trigger?: string; // "met" (tripwire) | "change" (monitor: fires when the value moves)
  check_count?: number; // evaluations so far — with fire_count, a lifetime fire RATE
  fire_count?: number;
  consecutive_fires?: number; // back-to-back fires; the flapping signal
  repeat?: boolean; // firing leaves it armed — only a deadline or a clear ends it
  run_prompt?: string; // on met, enqueued as a one-shot turn in run_session
  run_session?: string;
  last_reason?: string;
  last_evidence?: string;
  last_checked?: number | null; // last out-of-band verifier check (epoch seconds)
  finished_at?: number | null; // met/expired time (epoch seconds); the met path sets THIS, not last_checked
  created_at?: number;
};

export type ScheduledJob = {
  context_id?: string | null;
  origin_session?: string | null;
  id: string;
  prompt: string;
  schedule: string;
  agent_name?: string;
  created_at?: string;
  next_fire?: string | null;
  last_fire?: string | null;
  enabled?: boolean;
  /** IANA tz the cron is evaluated in (recurring jobs only); null/absent = UTC. */
  timezone?: string | null;
  /** Outcome tracking (#3376): back-to-back failed runs — resets the moment one succeeds. */
  consecutive_failures?: number;
  /** The last failed run's error text; null/absent when none was recorded. */
  last_error?: string | null;
  /** ISO time of the last run that worked; null/absent when none has yet. */
  last_ok?: string | null;
};

/** One entry of a job's run history (`GET /api/scheduler/jobs/{id}/runs`, ADR 0135 D8):
 *  one claimed fire slot, newest first. `started_at` / `ended_at` / `duration_s` /
 *  `reported` are the S2 keys — absent or null on rows written before the ledger kept them. */
export type ScheduledJobRun = {
  job_id?: string;
  /** The slot the run was claimed for (ISO) — the run's time. */
  scheduled_for: string;
  /** The ledger's dispatch state: claimed / running / unknown / retryable / settled /
   *  interrupted / interrupted_needs_operator. */
  state: string;
  /** The turn's terminal A2A state once known (completed / failed / canceled / …). */
  task_state?: string | null;
  /** true / false for a settled run whose outcome was recorded, else null. */
  ok?: boolean | null;
  error?: string | null;
  task_id?: string | null;
  message_id?: string | null;
  /** The job generation the run belongs to — a re-created id starts a new one. */
  job_created_at?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  duration_s?: number | null;
  /** true = posted its result, false = completed with nothing to report, null = unknown. */
  reported?: boolean | null;
};

export type Subagent = {
  name: string;
  description: string;
  enabled: boolean;
  tools: string[];
  default_tools: string[];
  max_turns: number;
  default_max_turns: number;
  // The operator's declared model pin — a scalar or an ADR 0133 fallback chain. Lets the
  // Model-roles line read `researcher`'s chain from the registry, since its pin lives on a
  // typed config field and is excluded from the `subagent_overrides` map (ADR 0133 M7c).
  model?: string | string[];
};

// A live wired tool (Agent → Tools): its source (core/plugin/mcp) + the subsystem
// category it's grouped under in the console. `enabled: false` = present in the
// assembled catalog but dropped by the tools.disabled denylist (still listed so the
// operator can toggle it back on).
export type ToolInfo = {
  name: string;
  description: string;
  source: "core" | "plugin" | "mcp";
  category?: string;
  enabled: boolean;
  /** Held for subagents (`tools.subagent_only`, ADR 0117): live, but not the lead's, and
   *  outside the response's `count`. */
  subagent_only?: boolean;
};

export type ToolCall = {
  id: string;
  name: string;
  input?: string;
  /** Result preview. A `task` delegation the operator cancelled (Tier 2 Stop) settles
   *  through the normal tool_end stream with `status: "error"` and an output that starts
   *  with the `[delegation cancelled by the user` sentinel (graph/agent.py) — the only
   *  client-visible signal telling "cancelled" apart from a real failure, and the one the
   *  card's local dismiss keys off (chat/dismissedToolCalls.ts, #3095). */
  output?: string;
  /** True pre-truncation result size in chars (#2775) — `output` is the capped
   *  wire preview, so the context-cost chip must estimate from this instead. */
  outputChars?: number;
  status: "running" | "done" | "error";
  /** In flight when its turn PARKED on the operator (input-required, #3946): the call is
   *  waiting on a human, not working — rendered as waiting (no spinner, no climbing
   *  timer). Cleared when the turn resumes or the card settles. */
  paused?: boolean;
  /** Still in flight when its turn was STOPPED (operator Stop / CancelTask, #4076): the call
   *  never completed, so it settles with `status: "done"` (no spinner) but renders neutral
   *  "stopped" — never the ✓ a call that actually returned gets. Survives reload: the live
   *  Stop stamps it on the persisted bubble, and durable hydration / reattach stamp it off a
   *  `canceled` task state. */
  stopped?: boolean;
  /** Client wall-clock when the start frame arrived (ms epoch). */
  startedAt?: number;
  /** `startedAt` is NOT when the call started: the start frame was REPLAYED from a task
   *  snapshot (reload / reattach), so `now - startedAt` would measure the replay, not the
   *  call (#4076). A duration is then taken only from the wire's measured `durationMs`. */
  startReplayed?: boolean;
  /** Elapsed start→end: the server-measured execution time off the end frame when it
   *  carries one, else stamped client-side when the end frame arrives. Absent when unknown —
   *  the card then shows no duration rather than a fake one. */
  durationMs?: number;
  /** id of the enclosing `task` tool, if this call ran inside a subagent. */
  parentId?: string;
  /** An `@`-mention card's addressed coding agents' live state (#3979), keyed by
   *  participant name — `@a @b` is one card over two delegates. */
  delegateProgress?: Record<string, DelegateProgress>;
  /** A call a DELEGATE made (a coding agent's reply timeline), not one of this agent's own
   *  tools: no Tools-settings link, and its icon comes from ACP's `kind`, not its name. */
  delegated?: { kind?: string };
};

/** A tool call a coding-agent delegate is making, as its live view shows it (#3979). */
export type DelegateTool = {
  id?: string;
  name: string;
  /** ACP's classification: read / edit / execute / search / fetch / think / … */
  kind?: string;
  status: "running" | "completed" | "failed" | string;
  locations?: Array<{ path: string; line?: number }>;
};

/** One step of a delegate reply's run, in order (graph/delegate_progress.py): a run of its
 *  text, or a tool call it made between runs. Rendered as the reply bubble's parts. */
export type DelegateTimelineEntry =
  | { type: "text"; text: string }
  | {
      type: "tool";
      id: string;
      name: string;
      kind?: string;
      status: "completed" | "failed";
      input?: string;
      output?: string;
    };

/** One entry of a coding agent's own plan (its todo list). */
export type DelegatePlanEntry = { content: string; status: "pending" | "in_progress" | "completed" | string };

/** A coding-agent delegation's live state — a WHOLE snapshot (latest wins), bounded
 *  server-side (graph/delegate_progress.py), on the delegate-progress-v1 frame (#3979). */
export type DelegateProgress = {
  target: string;
  plan?: DelegatePlanEntry[];
  currentTool?: DelegateTool;
  recentTools: DelegateTool[];
  toolCount: number;
  /** The tail of what the coder has said so far. */
  text?: string;
  done: boolean;
  ok: boolean;
};

/** The wire event: which card (`id`) a snapshot belongs to — an `@` mention card's tool
 *  call id, or a `delegate_to` ask's id. */
export type DelegateProgressEvent = DelegateProgress & { id: string };

/** Wire shape of a single tool event streamed over the A2A tool-call DataPart. */
export type ToolEvent = {
  id: string;
  name: string;
  phase: "start" | "end";
  input?: string;
  output?: string;
  /** True pre-truncation result size in chars, from the wire fragment (#2775). */
  outputChars?: number;
  error?: boolean; // an "end" that failed (phase "failed" on the wire) → card shows the X
  /** The server-measured execution time, on an end frame (#4076). */
  durationMs?: number;
  /** Replayed from a task snapshot (reload / reattach), not seen live — so the client's
   *  clock between this frame and its pair measures nothing (#4076). */
  replayed?: boolean;
  /** id of the enclosing `task` delegation when this is a subagent's own tool call —
   *  set server-side so nesting is explicit (by id), not inferred from frame order. */
  parentId?: string;
};

// A background subagent job (ADR 0050) as returned by GET /api/background and
// carried (partially) on the background.{started,completed} bus events.
export type BackgroundJobDTO = {
  id: string;
  status: "running" | "completed" | "failed" | "canceled";
  subagent_type: string;
  description: string;
  origin_session?: string;
  result?: string;
  created_at?: string;
  completed_at?: string;
  /** Why a job that did not complete ended (#3945), e.g. "interrupted: the server
   *  restarted before the job finished". Empty for a completed job. */
  error?: string;
};

// A renderable UI component (ADR 0051 Slice 2) carried on a component-v1 DataPart and
// rendered inline by the curated chat component registry.
export type ComponentSpec = { component: string; props: Record<string, unknown> };

// An ordered render block of an assistant turn (bug-fix: preserve text↔tool order).
// A run of answer text, or a group of consecutive top-level tool calls, in emission
// order — so a pre-tool preamble renders ABOVE the tool cards and post-tool text
// below them. `ids` reference the canonical entries in `ChatMessage.toolCalls`, so
// live status + subagent nesting stay in one place (resolved at render).
/** One credential the target must re-supply after importing a snapshot (ADR 0091 D2).
 *  Names and descriptions only — a value never crosses this boundary. */
export type SnapshotSecret = {
  name: string;
  kind: "config" | "mcp_env" | "mcp_header" | "plugin" | string;
  description: string;
  /** Whether the EXPORTING agent had one. False = a plugin declares it but nobody filled
   *  it in, so it is worth asking for but wasn't in use here. */
  was_set: boolean;
};

/** The dry-run review of an agent snapshot export. */
export type SnapshotReview = {
  filename: string;
  bytes: number;
  definition_sha256: string;
  required_secrets: SnapshotSecret[];
  /** Pattern-sweep hits keyed by where they were found (`operator.project_dir`, `SOUL.md`). */
  pattern_redactions: Record<string, string[]>;
  notes: string[];
};

/** One pinned plugin a snapshot would install (ADR 0091 D3). */
export type SnapshotPluginPin = {
  id: string;
  url: string;
  ref: string;
  /** Whether this box already installs from that source. Advisory — it sharpens the
   *  acknowledgement ("2 are from somewhere you haven't used"), it never gates. */
  recognized: boolean;
};

/** What importing a snapshot WOULD do — returned before anything is applied. */
export type SnapshotImportPlan = {
  mode: "plan";
  agent_name: string;
  plugins: SnapshotPluginPin[];
  required_secrets: SnapshotSecret[];
  /** Config keys that GRANT a capability rather than describe one. */
  capabilities: { key: string; grants: string }[];
  has_soul: boolean;
  skill_files: number;
  mcp_servers: string[];
  notes: string[];
  /** True when applying would install and run plugin code. */
  runs_code: boolean;
};

/** The outcome of an applied import. */
export type SnapshotImportResult = {
  mode: "applied";
  name: string;
  workspace_id: string;
  path: string;
  installed: string[];
  failed: { id: string; url: string; error: string }[];
  missing_secrets: string[];
  notes: string[];
  complete: boolean;
};

export type ChatPart =
  | { kind: "text"; text: string }
  | { kind: "reasoning"; text: string }
  | { kind: "tools"; ids: string[] }
  // An inline component (component-v1) at its emission position, so it renders ABOVE the
  // answer text that streams in after it — not shoved below (#1323).
  | { kind: "component"; spec: ComponentSpec };

/** Per-turn token usage + cost, accumulated across the turn's LLM calls — lifted off the
 *  terminal cost-v1 extension (A2A ext, ADR 0006 — URI-keyed artifact metadata). `inputTokens` is the SUM of prompt tokens
 *  across the turn's calls (so a tool-loop turn counts each model call's prompt), NOT the live
 *  context-window fill; it's a per-turn spend/size readout, not a context-fullness gauge. */
export type TurnUsage = {
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
  /** Prompt tokens served from the model's cache (subset of inputTokens). */
  cacheReadTokens: number;
  /** Prompt tokens written to the cache this turn (subset of inputTokens). */
  cacheCreationTokens: number;
  costUsd?: number;
  durationMs?: number;
};

/** Live context-window readout for a turn (terminal context-v1 DataPart, #1372). Unlike
 *  TurnUsage (per-turn spend), `contextTokens` is the PEAK single-call prompt size — the
 *  actual context-window fill. `compactionAtTokens` is the absolute summarization threshold
 *  when the operator's trigger is token-based (`tokens:N`); fraction:/messages: triggers have
 *  no surfaceable token denominator (the gateway exposes no per-model window), so the meter
 *  shows the size without a bar. */
export type ContextWindow = {
  contextTokens: number;
  compactionAtTokens?: number;
  maxTokens?: number;
  /** The configured compaction trigger string, for the tooltip (e.g. "tokens:120000"). */
  trigger?: string;
  enabled?: boolean;
  /** What the NEXT request on this thread starts from (last prompt + completion) —
   *  a floor, not a promise (#2773, ADR 0101 D6). Absent on pre-#2789 backends. */
  projectedTokens?: number;
};

/** Emphasis tone for a local SYSTEM NOTE (a role-"system" message without a `report`) —
 *  e.g. a slash-command confirmation, a status line, or a warning. The reusable seam for
 *  posting non-agent, in-thread notices is `ChatSessionSlot.noteToThread(text, { tone, title })`,
 *  exposed to forks via the slash + composer registries. Every note renders as a NoteCard;
 *  add a tone here + its icon in NoteCard.tsx + a `.note-card--<tone>` rule in chat.css. */
export type SystemNoteTone = "info" | "warning" | "danger" | "success";

/** Who authored a message, when it wasn't the lead agent (#3042).
 *
 * Set on an `assistant`-role message answered by an `@<name>`-addressed delegate. The
 * ROLE deliberately stays "assistant": every existing renderer, exporter and reconciler
 * keeps working, and attribution is an additive overlay rather than a fourth role that
 * each of them would have to learn. Absent → the lead agent spoke, as always. */
/** An addressable participant offered by the composer's `@` popover (#3042). Shaped
 *  like SlashCommand on purpose — one popover renders both. */
export type MentionTarget = {
  name: string;
  /** The delegate type (`acp`, `a2a`, `model`, …). */
  kind: string;
  description: string;
  usage: string;
};

export type MessageAuthor = {
  /** The delegate's name, exactly as it resolves for `@<name>`. */
  name: string;
  /** Its delegate type (`acp`, `a2a`, `model`, …) — drives the roster icon. */
  kind?: string;
};

/** One exchange in an `@`-addressed turn (#3051). A chain sends several — the operator
 *  addressed proto, proto addressed claude-code — and each is a participant speaking,
 *  so each becomes its own authored message rather than being collapsed into the last
 *  one's answer. */
export type RoomReply = {
  /** Set on the lead's OUTGOING ask (`lead → proto`): the participant being addressed,
   *  with no `author` (the lead is speaking). The reply that follows is `author`-stamped
   *  as the participant. One or the other, never both. */
  addressedTo?: string;
  /** The participant who authored a REPLY. Absent on an outgoing ask. */
  author?: MessageAuthor;
  /** The server declares that the turn's canonical answer text RESTATES this reply
   *  (#3449): an `@`-addressed turn short-circuits the lead, so its answer artifact is
   *  composed from these replies purely as the whole for consumers that can't render
   *  per-exchange frames. Rendering this bubble AND that answer shows the same words
   *  twice. Absent on every reply that is not in the lead's answer — a `delegate_to`
   *  exchange the lead then synthesizes, a drained background reply — and absent from
   *  an older server, which is simply the pre-fix behavior. */
  inAnswer?: boolean;
  /** The ROOM's own copy, not a participant's: the part of an addressed turn's answer
   *  that no bubble carries — a clipped catch-up window, the round cap, a line composed
   *  for an exchange that produced no reply text (a failed address). Sent as its own
   *  frame precisely so the console can render the whole answer exactly once without
   *  having to recognise the server's attribution format (#3449). No author, no
   *  `addressedTo`; `text` is the copy. */
  note?: boolean;
  /** Who did the addressing: the operator, or the participant whose reply named this one. */
  from: string;
  text: string;
  ok: boolean;
  /** The frame's id on the wire: a drained background reply's job id (`bg-…`), an ask's
   *  delegation id. The live bus publishes the same value as `message_id`, so the bubble a
   *  durable read rebuilds can take the id the live one already has (liveRoomBubbleId). */
  id?: string;
  /** Set when a chain stopped here, and why (`self_mention` / `per_target_limit`). */
  stopped?: string;
  /** On an outgoing ask: the delegation's one-line summary, which the chat shows instead of
   *  the full query (`text`); a background delegation's job id; the dispatch error. */
  delegation?: Delegation;
  /** On a coding delegate's reply: its run in order — narration and the tool calls between
   *  it — so the bubble renders like a native turn instead of narration with gaps. */
  timeline?: DelegateTimelineEntry[];
};

/** What the chat shows for a delegation instead of its whole prompt. */
export type Delegation = {
  /** One line, written by the lead for the operator (or the prompt's first sentence). */
  summary?: string;
  /** Ran detached: the reply arrives later, through the background drain. */
  background?: boolean;
  /** The background job, whose status the row tracks (`bg-…`). */
  jobId?: string;
  /** The dispatch itself failed (an unknown delegate, …) — the reason. */
  error?: string;
  /** The ask's id on the wire (the delegation's run) — what its live progress is keyed by. */
  id?: string;
  /** A coding delegate's live state while it works, and its final state after (#3979). */
  progress?: DelegateProgress;
};

/** Operator messages folded into a running turn at one model-call boundary (#2959). */
export type ConsumedSteer = { id: string; text: string };

/** An operator message queued into a RUNNING turn, not yet folded in. One queue per chat
 *  holds both kinds, because the server drains both from one steering queue: a steer into
 *  this browser's own stream, and an interjection into an attended SERVER-fired turn —
 *  which carries that turn's durable task id, so the console can tell when the turn it
 *  was sent to is over and settle or re-send whatever the turn never reached. */
export type QueuedSteer = ConsumedSteer & {
  /** Typed words for recall, separate from the attachment-labelled bubble. */
  draftText?: string;
  /** Pipeline context plus typed words, retained for retries. */
  sendAs?: string;
  images?: { b64: string; mime: string; name: string }[];
  serverTaskId?: string;
  /** The submission never got an answer (the request failed, or the tab reloaded while it
   *  was in flight), so the console does NOT know whether the server queued it. Absence
   *  from the steering queue then means "never arrived", not "the agent read it" — which is
   *  the difference between handing the operator their words back and settling a bubble the
   *  agent never saw. */
  unconfirmed?: boolean;
};

/** What a Home entry is about (ADR 0135 D9, #5545): the `{kind, importance, source,
 *  notice_id}` the server stamps on an owner notice it writes into Home's thread
 *  (`graph/home_entries.py`, `additional_kwargs.protoagent_home_entry`). Field names are the
 *  wire's. `source` names the raising code path ("decision", "fleet-health", "scheduler",
 *  "watch", "spend-cap", …); a decision's `notice_id` is `decision-<id>`. A scheduled
 *  result (`source: "scheduler"`) also carries the run it reports: `activity_context` is the
 *  thread the fire's full turn lives in and `task_id` is that turn, which is what the card's
 *  "View full result" reads. Both are absent on entries written before they were stamped. */
export type HomeEntry = {
  kind: "notify" | "question" | "review" | (string & {});
  importance: "low" | "normal" | "high" | (string & {});
  source: string;
  notice_id?: string | null;
  activity_context?: string | null;
  task_id?: string | null;
};

export type ChatMessage = {
  /** Original model text of a Preview pick or variation choice, including any continuation. Never render it. */
  pickText?: string;
  /** Hidden reference retained on an outgoing turn so regenerate can resend it. */
  continuationContext?: string;
  /** Bounded image previews only (small data URLs, longest edge ≤ 320px); originals travel
   *  via the API, never here. A visible attachment send carries these into the turn's durable
   *  history alongside its `display` text (ADR 0104, bd-62xi), so a chat rebuilt in another
   *  browser restores the same inline thumbnails — falling back to the "Attached: <name>" text
   *  when a turn stored none (older chats, a preview that failed, or dropped under quota). */
  attachments?: { name: string; mime: string; thumb: string }[];
  id?: string;
  role: "user" | "assistant" | "system";
  /** Operator withdrawal event; preserve its stored user role. */
  protoagent_directive_withdrawn?: { id: string };
  content: string;
  /** Set when this message came from an addressed participant rather than the lead
   *  agent — see `MessageAuthor`. */
  author?: MessageAuthor;
  /** Set on the lead's OUTGOING delegation ask (#3042): the participant it addressed.
   *  Renders a `→ @name` header on an otherwise-ordinary lead bubble, so the operator
   *  sees what was delegated. Distinct from `author` (a participant's reply). */
  addressedTo?: string;
  /** On an outgoing ask: the summary / background job / error the delegation row shows. */
  delegation?: Delegation;
  /** This turn's answer was spoken by ADDRESSED PARTICIPANTS, whose own bubbles carry
   *  it — so the turn's canonical answer text (which merely restates them for clients
   *  that cannot render bubbles) must never be landed on this turn, by any of the five
   *  producers of it: the terminal replace, the stranded-turn watchdog, the post-stream
   *  reconcile, reattach, or ADR 0104 boot hydration. Stamped on every bubble of the
   *  turn so whichever survives its settle persists the fact (#3449, `turnText.ts`). */
  answeredByParticipants?: boolean;
  toolCalls?: ToolCall[];
  components?: ComponentSpec[];
  /** Ordered render blocks (text runs + tool groups) built during streaming so the
   *  text/tool-call order is preserved. Absent on history-loaded messages, which fall
   *  back to the grouped reasoning→toolCalls→content layout. */
  parts?: ChatPart[];
  /** LIVE-ONLY streamed tool-argument previews (ADR 0118 D3), keyed by tool-call id — the
   *  per-tool-call buffer the console decodes off working frames (`chat/toolArgsBuffer`,
   *  structurally the `ToolArgsBuffer` view). Stamped while the turn streams so the WorkBlock can
   *  render a live artifact preview, and DROPPED when the turn settles: never persisted, never
   *  rebuilt on hydration/reattach (a reload shows the finished tool card, never a stale partial). */
  toolArgs?: Record<string, { arg: string; text: string; done: boolean }>;
  /** Streamed scratch_pad reasoning ("thinking") — rendered as a collapsible block
   *  above the answer; never part of `content`. */
  reasoning?: string;
  createdAt?: number;
  status?: "streaming" | "done" | "error";
  /** The turn is PAUSED on the operator (input-required / auth-required, #3946). The
   *  status stays `streaming` — the server still owns the turn and the answer continues
   *  it — but nothing is being produced, so the bubble renders as waiting: no streaming
   *  spinner, no running-card timers. Cleared when the turn resumes or settles. */
  paused?: boolean;
  /** The turn was STOPPED before it finished (operator Stop / a `canceled` task, #4076) —
   *  the footer carries a quiet "Stopped" marker so a reload still says why it ends early. */
  stopped?: boolean;
  /** A durable read confirmed a stopped tool turn has no answer to repair. */
  confirmedEmptyStop?: boolean;
  /** A2A task id for this turn — persisted so a stuck `streaming` message can be
   *  reconciled against the server's task state on reload (self-heal). */
  taskId?: string;
  /** Set on a bubble FROZEN out of a longer turn by an inline split — the console
   *  cuts its live assistant message in two to place a consumed mid-turn steer
   *  (#3150) or a delegation exchange (#3042) where it actually happened. Holds the
   *  id of the turn's continuation (the still-live bubble), which is what makes the
   *  pieces addressable as ONE turn: the authoritative frames carry the WHOLE turn's
   *  text, so it is distributed across them rather than re-landed on each
   *  (`turnText.ts`). Persisted — the split outlives the stream that made it. */
  splitOf?: string;
  /** Trigger origin of a SERVER-INITIATED turn (#3028): a scheduled fire ("scheduler"), a
   *  watch reaction ("watch" / "watch-<id>"), a background push-resume ("background-resume"),
   *  or another autonomous wake. Set by ChatResumeWatch on the SETTLED message (never the live
   *  streaming preview), so ChatMessageView renders it as a compact, expandable result card
   *  instead of a full-size assistant bubble. Persisted, so the card treatment survives reload;
   *  absent on operator-initiated turns, which stay full-size. */
  origin?: string;
  /** Origin tag for a user turn a frame's send-to-chat bridge started (ADR 0118 D4), instead of
   *  the operator typing it. The turn is a NORMAL, visible user message — this only records WHERE
   *  the click came from, so the bubble can show a small "from ‹title›" label and the turn stays
   *  auditable as the user's. Two frame origins carry it:
   *    - an inline ARTIFACT frame (S10b): `{via, artifact_id, version}` — exactly the D4 metadata;
   *    - a plugin COMPONENT frame (S12b): `{via, kind, plugin}` — the component-v1 kind and the
   *      plugin that owns the frame (`plugin` null for a core frame kind).
   *  `title` is a display convenience the host supplies for the label. Absent on a normally-typed
   *  turn. */
  sentVia?:
    | { via: "artifact"; artifact_id: string; version: number; title?: string }
    | { via: "component"; kind: string; plugin: string | null; title?: string };
  /** A server turn's result that `chat.resumed` APPENDED, because this transcript had no
   *  preview of that turn to replace: a scheduled fire or a watch reaction that landed while
   *  some other turn here was still running. It is not that running turn's row. So the
   *  reattach key (`leadAssistantMessage`) skips it, as it skips a participant's row.
   *  Otherwise it would cancel the running turn's reattach, and an operator turn (which never
   *  gets a `chat.resumed` of its own) would stay "streaming" for good. Persisted, so a reload
   *  keys the same way. */
  outOfBand?: boolean;
  /** Background-agent report (ADR 0050/0062): the spawning job's id + title. The bubble
   *  shows the server's preview; this lets the card open the FULL report in the document
   *  viewer (fetched by id) instead of forcing a trip to the Activity/Background panel. */
  report?: { jobId: string; title: string };
  /** Home entry metadata: this message is a brief, an alert or a decision pointer written
   *  into Home's thread, and renders as a HomeAlertCard instead of a bubble. Its `content` is
   *  the entry's stored text (a bracketed reference head, then the title and any body). */
  home?: HomeEntry;
  /** Scheduled-task result delivered back to the chat that CREATED the schedule (#2990):
   *  a fire runs in Activity, but its outcome surfaces here as a ScheduledReportCard (first
   *  fire) or a compact ScheduledChip (`collapse` — a recurring re-fire). Injected
   *  display-only by ScheduledWatch from the `scheduler.completed` bus event; never streams. */
  scheduled?: {
    jobId: string;
    firedAt: string;
    summary: string;
    status?: "completed" | "failed" | "canceled";
    /** A recurring re-fire into this same session → render the compact one-line chip. */
    collapse?: boolean;
    /** The Activity thread the full turn lives in — the "View full result" target. */
    activityContext?: string;
    taskId?: string;
  };
  /** This turn's token usage + cost (terminal cost-v1 extension metadata). Shown as a small footer
   *  under the answer; absent on user turns and history saved before this shipped. */
  usage?: TurnUsage;
  /** This turn's context-window fill + compaction threshold (terminal context-v1 DataPart).
   *  Drives the meter in the same footer; absent on user turns / pre-ship history. */
  contextWindow?: ContextWindow;
  /** A nonterminal task snapshot restored by boot hydration. It is useful as a
   * visible fallback while a cold/failed reattach retries, but the first
   * authoritative Task snapshot must reset its replay-derived fields before
   * applying them so reasoning/tools/components are not duplicated. */
  durableSnapshotFallback?: boolean;
  /** Set on a local SYSTEM NOTE (role "system", no `report`) to tone its rendering — a
   *  reusable, non-agent in-thread notice (slash-command confirmation, status, warning).
   *  Posted via `noteToThread(text, { tone })`; system notes never carry the answer
   *  action row (copy/fork/regenerate) — those are answer-only. */
  noteTone?: SystemNoteTone;
  /** The card header for a local SYSTEM NOTE (#notecards). Optional: without it the card
   *  takes a leading bold lede (`**Goal set.** …`) as its title, else a label for its tone. */
  noteTitle?: string;
  /** Structured rendering for a LOCAL system note (same component-v1 shape the agent's
   *  inline `component` parts use): when present and valid, ChatMessageView renders this
   *  through the ChatComponent registry as a neutral in-thread card INSTEAD of the toned
   *  `.chat-note` markdown alert. `content` stays the plain-markdown fallback — the text
   *  export, copy, search, and any surface that doesn't render components still read it —
   *  so a malformed `component` degrades to today's note rendering. */
  component?: ComponentSpec;
  /** Display-only overlay that must NOT outlive the page (#2483): the chat store
   *  strips ephemeral messages at persist time, so a "/btw … saved nowhere" aside
   *  can't reappear from localStorage after a reload and make the promise a lie. */
  ephemeral?: boolean;
  /** Presentation-only labels for a submitted HITL form response (#4259) — see
   *  `FormResponseDisplay`. Set on the USER message that resumes an input-required form so the
   *  bubble renders a compact labeled card (schema titles + option labels) instead of the raw
   *  resume JSON — which stays this message's `content`, byte-identical, so the server resume
   *  value, the serialization, and the stored payload are all unchanged. Persisted so the card
   *  survives reload / session switch; absent on a typed turn, an `ask_human` free-text answer,
   *  an approval, a plugin composer-form, and any message saved before this shipped (those keep
   *  their legacy text). */
  formResponse?: FormResponseDisplay;
  /** Durable decisions-ledger identity from HITL wire; absent on legacy transcripts. */
  decisionId?: string;
};

// ── HITL form-response display metadata (#4259) ──────────────────────────────────
// A PRESENTATION-ONLY rendering of a submitted `request_user_input` form, captured at submit
// time in useHitl from the form's JSON Schema + the operator's answers. It never changes what
// is sent, serialized, stored, or wired — the canonical resume value stays the message's raw
// `content` JSON. ChatMessageView renders it as a compact key/value card so the operator sees
// what they answered (field titles, option labels) rather than the raw JSON.
export type FormResponseField = {
  /** The field's schema `title`, or its raw property key when the schema carried none. */
  label: string;
  /** The display value: a `oneOf`/`enum` option title, "Yes"/"No" for a boolean, selected
   *  option titles joined for a multi-select, or an em dash for an empty/skipped answer. */
  value: string;
};
export type FormResponseGroup = {
  /** A wizard step's title — set only for grouped multi-step forms; absent for a single step. */
  title?: string;
  fields: FormResponseField[];
};
export type FormResponseDisplay = {
  /** The form's title (`payload.title`), shown as the card heading when present. */
  title?: string;
  /** One group per wizard step (single-step forms yield a single untitled group). */
  groups: FormResponseGroup[];
};

// HITL (human-in-the-loop) request surfaced when a turn pauses as input-required
// — a `request_user_input` JSON-schema form (kind "form", multi-step = wizard) or
// an `ask_human` free-text question.
export type HitlFormStep = {
  schema: Record<string, unknown>; // JSON Schema (draft-07) of the step's fields
  uiSchema?: Record<string, unknown>;
  title?: string;
  description?: string;
};
export type HitlApprovalOption = {
  value: string;
  label: string;
  kind?: "allow_once" | "reject_once" | string;
  primary?: boolean;
};

export type HitlDisplayTable = {
  component: "table";
  props: {
    columns: string[];
    rows: (string | number | boolean | null)[][];
  };
};

export type HitlPayload = {
  // Inert presentation only; host actions still own the interrupt response.
  display?: HitlDisplayTable;
  kind?: "form" | "approval" | "decision";
  /** Present only when the server persisted the decision in its ledger. */
  decision_id?: string;
  title?: string;
  description?: string;
  steps?: HitlFormStep[];
  question?: string; // ask_human shape
  detail?: string; // approval shape — the command/action being approved
  // Approval with its own choices (e.g. register_local_project outside the onboarding
  // root: Allow read-only / Allow read-write / Deny). Each button resumes with `value`
  // verbatim. Absent ⇒ the classic Approve / Deny.
  options?: HitlApprovalOption[];
  // false ⇒ this gate can't be approved "for the session" (it moves the fence, or it is
  // a floor like permanent delete) — the console hides "Approve & don't ask again".
  session_allow?: boolean;
  // #1701 Slice 2: set when this input-required is a PLUGIN composer-form (not a graph
  // interrupt). The console redeems the answers via POST /api/chat/commands/submit with
  // this id instead of resuming the agent graph.
  plugin_callback_id?: string;
};


export type Task = {
  ask?: string | null;
  links?: { ref: string; kind?: string; state?: string; reason?: string }[];
  session_id?: string | null;
  id: string;
  title: string;
  status?: string;
  description?: string;
  priority?: number | string;
  issue_type?: string;
  type?: string;
  assignee?: string;
  created_at?: string;
  updated_at?: string;
  closed_at?: string | null;
  close_reason?: string | null;
  // Whether an `in_progress` task is actually being worked (ADR 0129 D9/S12, bd-2grd8): a turn
  // is driving it ("driven"), it has gone quiet ("idle"), or the stall loop has parked it
  // ("stalled"). Set only on `in_progress` tasks; absent on older servers (treated as driven).
  activity?: "driven" | "idle" | "stalled";
};

export type AgentConfig = {
  // Where turns run: "native" (the built-in LangGraph loop on the model gateway) or
  // "acp:<agent>" (hand each turn to a CLI coding agent over ACP — ADR 0033).
  agent_runtime?: string;
  // The registry of model connections (ADR 0106). Setup writes exactly one; everything
  // afterwards is managed in Settings ▸ Model ▸ Connections.
  providers?: {
    id: string;
    type: string;
    label?: string;
    base_url?: string;
    // Split out to secrets.yaml on write — it never lands in the tracked YAML.
    api_key?: string;
  }[];
  model: {
    // Qualified: `<connection-id>:<model>`. `provider` / `api_base` / `api_key` are the
    // pre-registry shape, still accepted so an older client keeps working, but setup no
    // longer writes them.
    name: string;
    provider?: string;
    api_base?: string;
    api_key?: string;
    temperature: number;
    max_tokens: number;
    max_iterations: number;
  };
  subagents: {
    researcher: {
      enabled: boolean;
      tools: string[];
      max_turns: number;
    };
  };
  middleware: {
    knowledge: boolean;
    audit: boolean;
    memory: boolean;
    scheduler: boolean;
  };
  knowledge: {
    db_path: string;
    embed_model: string;
    top_k: number;
  };
  identity: {
    name: string;
    // Omitted when blank (#5812), so the agent keeps the machine's Operator.
    operator?: string;
  };
  auth: {
    token: string;
  };
  discord?: {
    enabled: boolean;
    bot_token?: string;
    admin_ids: string[];
  };
  runtime: {
    autostart_on_boot: boolean;
  };
  operator?: {
    allowed_dirs: string[];
    project_dir?: string;
  };
  plugins?: {
    enabled?: string[];
  };
  // Empty-chat starter chips (#4570). `show_starter_prompts` toggles them for this agent;
  // `starter_prompts` is the operator's list ({label, prompt, note?}) — absent/null keeps
  // the built-in defaults, `[]` shows none. Edited in Settings ▸ Behavior ▸ "Starter prompts".
  chat?: {
    show_starter_prompts?: boolean;
    starter_prompts?: { label: string; prompt: string; note?: string }[] | null;
  };
};

export type ConfigPayload = {
  config: AgentConfig;
  soul: string;
};

export type SetupStatus = {
  setup_complete: boolean;
  presets: string[];
};

// Telemetry (ADR 0006 Slice 3) — mirrors /api/telemetry/* (telemetry_store.py).

// One row of TelemetrySummary.by_model — cost/token totals plus this model's
// OWN p50/p95/p99 duration (#2678), computed from the same turns already
// recorded, distinct from the turn-level percentiles alongside it.
export type TelemetryByModelRow = {
  model: string;
  turns: number;
  cost_usd: number;
  total_tokens: number;
  p50_duration_ms: number;
  p95_duration_ms: number;
  p99_duration_ms: number;
  /** This lane's OWN cache figures (#3342) — the store-wide ratio is the mean of
   *  every lane, so a model that caches nothing hides behind one that caches well.
   *  Optional: a fleet member on a pre-#3342 backend sends neither. */
  cache_hit_ratio?: number;
  p95_context_tokens?: number;
  input_tokens?: number;
  cache_read_input_tokens?: number;
  cache_creation_input_tokens?: number;
};

// One row of TelemetrySummary.by_tool (#2697) — per-tool p50/p95/p99 EXECUTION
// duration (on_tool_start→on_tool_end in the turn loop), not the whole-turn
// figures. `calls` is the number of duration samples aggregated, which can be
// less than the turn-level `tool_calls` total when a call didn't carry a
// duration (an older row, or a tool_end producer that doesn't stamp one).
// Sorted by p95 descending server-side — slowest tools lead.
export type TelemetryByToolRow = {
  tool: string;
  calls: number;
  p50_duration_ms: number;
  p95_duration_ms: number;
  p99_duration_ms: number;
};

export type TelemetrySummary = {
  turns: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cache_read_input_tokens: number;
  cache_creation_input_tokens: number;
  cost_usd: number;
  llm_calls: number;
  tool_calls: number;
  avg_duration_ms: number;
  p50_duration_ms: number;
  p95_duration_ms: number;
  p99_duration_ms: number;
  /** Share of RESOLVED turns that succeeded (#3004) — the denominator is
   *  `resolved`, not `turns`, so a leg parked awaiting a human counts as neither
   *  a success nor a failure. */
  success_rate: number;
  /** Turns that reached a success/failure outcome. `turns - resolved` is the
   *  number of legs parked awaiting a human. Absent on pre-#3004 backends. */
  resolved?: number;
  cache_hit_ratio: number;
  /** Context-fill series (#2773, ADR 0101 D6) — peak/p95 of per-turn context-window
   *  fill, zero rows excluded. Absent on pre-#2789 backends. */
  max_context_tokens?: number;
  p95_context_tokens?: number;
  by_model: TelemetryByModelRow[];
  by_tool: TelemetryByToolRow[];
};

// Trajectory read surface (ADR 0102 S2, #2806) — the per-conversation event
// stream and the availability-joined call reconstruction behind /trajectory.
export type TrajectoryEvent = {
  index: number;
  ts?: string;
  t: "request" | "response" | "surface_op" | string;
  // request
  model?: string;
  tools_count?: number;
  msgs?: { id?: string | null; role: string; sha: string; chars: number }[];
  // response
  status?: string;
  error?: string;
  usage?: { input?: number; output?: number; cache_read?: number; cache_creation?: number };
  // surface_op
  op?: string;
  cause?: string;
  removed?: number;
  kept?: number;
  rewritten_ids?: string[];
};

export type TrajectoryCall = {
  found: boolean;
  call: number;
  calls: number;
  model: string;
  ts: string;
  messages: { id?: string | null; role: string; sha: string; chars: number; status: string; preview?: string }[];
  availability: { available: number; rewritten: number; missing: number };
};

export type TelemetryTurn = {
  /** Stable per-ROW identity (#3001). A HITL park/resume is two rows sharing one
   *  `task_id`, so `task_id` is not unique and must not be used as a React key.
   *  Absent only on rows from a pre-#3001 fleet member. */
  row_id?: number;
  task_id: string;
  session_id: string;
  state: string;
  success: number;
  model: string;
  models?: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cache_read_input_tokens: number;
  cache_creation_input_tokens: number;
  cost_usd: number;
  duration_ms: number;
  llm_calls: number;
  tool_calls: number;
  created_at: string;
  ended_at: string;
  // Langfuse trace for this turn — empty/absent when tracing was off. Paired
  // with /api/telemetry/recent's `langfuse_trace_url_template` to deep-link.
  trace_id?: string | null;
  /** Peak single-call prompt size = this turn's context-window fill (#2773).
   *  0/absent for turns recorded before the column existed. */
  context_tokens?: number;
  /** Derived per-turn cache-hit ratio (cache reads / prompt tokens), from recent(). */
  cache_hit_ratio?: number;
  /** Why a failed or canceled turn ended, redacted and clipped server-side (#4726).
   *  Empty/absent for completed turns and rows recorded before the column existed. */
  error?: string | null;
  /** The delegation-ledger run this turn ran in (#4726): the chat turn's own task id for a
   *  top-level turn, the spawning turn's for a background job's. Absent on older rows. */
  run_id?: string | null;
};

/** One durable delegation edge of a run (`delegations` row, observability/ledger_store.py).
 *  `at` is when the row was written: the end of a dispatch, or the spawn of a background job
 *  (`origin: "background"`), whose duration is settled onto the row later. */
export type RunEdgeRow = {
  edge_id: number;
  at: string;
  from_agent: string;
  to_kind: string;
  to_name: string;
  to_instance?: string;
  what: string;
  session_id: string;
  parent_task_id?: string;
  task_id: string;
  outcome: string;
  error?: string | null;
  duration_ms: number;
  cost_usd: number | null;
  origin: string;
  edge_uuid: string;
  parent_uuid: string;
  run_id: string;
  /** The completion check's verdict for a subagent: complete / incomplete / partial, "" unchecked. */
  completion?: string | null;
  nudges?: number | null;
};

/** One edge still in flight (graph/ledger.py `_LIVE`). Its `id` is the `edge_uuid` the
 *  durable row will carry once it closes; `started_at` is epoch seconds. */
export type RunLiveEdge = {
  id: string;
  parent_id: string;
  run_id: string;
  from?: string;
  to_kind: string;
  to_name: string;
  to_instance?: string;
  what?: string;
  session_id?: string;
  task_id?: string;
  origin?: string;
  started_at: number;
  status?: string;
  completion?: string;
  nudges?: number;
  progress?: Record<string, unknown> | null;
};

/** `GET /api/runs/{id}` (#4726). `resolved_from` is the id asked for when the route had to
 *  resolve it (a job, workflow run, coder task or edge id) to the run it belongs to. */
export type RunRecord = {
  run_id: string;
  resolved_from: string;
  edges: RunEdgeRow[];
  turns: TelemetryTurn[];
  live: RunLiveEdge[];
  langfuse_trace_url_template?: string | null;
  tracing_enabled?: boolean;
};

export type TelemetryInsights = {
  turns: number;
  flagged: (TelemetryTurn & { reasons: string[] })[];
  flagged_count: number;
  levers: {
    cache: {
      hit_ratio: number;
      read_tokens: number;
      est_savings_usd: number;
      // Is caching engaging at all? false = at least one lane bills full input
      // price; null/undefined = not enough evidence to judge (#3342).
      engaging?: boolean | null;
      model?: string;
      /** The lanes that are cold, named. `model` above is the DOMINANT model, which
       *  is usually the one caching fine — naming it would accuse the wrong lane. */
      cold_lanes?: { model: string; turns: number }[];
    };
    routing: { by_model: TelemetryByModelRow[] };
    success_rate: number;
  };
  unproven_levers: string[];
};

// Fleet telemetry (ADR 0006 fleet extension, Slice 1) — mirrors GET /api/telemetry/fleet,
// the hub-side read-only rollup fanned out across fleet members. Rendered in the core
// Telemetry surface's Fleet section (Slice 2). Read-only: there is no write path here.
export type FleetRollup = {
  turns: number;
  cost_usd: number;
  success_rate: number;
  cache_hit_ratio: number;
};

// One flagged problem's evidence: the member, the full per-turn row that tripped the
// signal, its trace_id, the resolved Langfuse link, and the turn's timestamp.
export type FleetFlagEvidence = {
  member: string;
  turn: Partial<TelemetryTurn>;
  trace_id: string | null;
  trace_url: string | null;
  timestamp: string | null;
};

export type FleetFlag = {
  // The member's routing SLUG (its immutable id) — for display, resolve the label
  // from the members map instead (see fleetRollup.fleetFlagRows).
  member: string;
  reasons: string[];
  evidence: FleetFlagEvidence;
};

export type FleetMemberTelemetry = {
  name: string;
  // Display label. Distinct from the members-map key (the routing slug): a live
  // member is keyed by its immutable id (e.g. "protoEngineer-ba4c") while displaying
  // "protoEngineer"; the host is keyed "host" while displaying "main".
  label: string;
  host: boolean;
  remote: boolean;
  running: boolean;
  // The member answered the rollup fan-out. `false` → an informational unreachable
  // row: reported, never restarted, never a failure of the rollup.
  reachable: boolean;
  telemetry_enabled: boolean;
  rollup: FleetRollup | null;
  flags: FleetFlag[];
};

export type FleetTelemetry = {
  enabled: boolean;
  summary: TelemetrySummary | null;
  insights: TelemetryInsights | null;
  // `false` for a single-box install (no peers) — the surface then shows today's
  // per-instance view unchanged, with no Fleet section.
  fleet: boolean;
  langfuse_trace_url_template: string | null;
  // Keyed by routing slug; the host is under the reserved "host" key.
  members: Record<string, FleetMemberTelemetry>;
};

// Playbooks (skills surface, ADR 0009) — mirrors /api/playbooks (skills.db).
export type Playbook = {
  id: number;
  name: string;
  description: string;
  tools_used: string[];
  source: string;        // "disk" (pinned SKILL.md) | "emitted" (agent-learned)
  confidence: number;
  last_used: string | null;
  created_at: string | null;
  // Tier (ADR 0041 layered skills): "private" | "commons". Present only when the
  // index is layered (the agent reads a shared commons ∪ its private library);
  // absent in scoped/shared mode, where there's a single library and no promote.
  tier?: "private" | "commons";
  // Skills CRUD — the list route tags each row so the UI shows edit/delete only on
  // skills the operator owns: "user" (authored SKILL.md) and "learned" (agent-
  // emitted) are editable; "bundled" (shipped example) and "commons" are read-only.
  origin?: "user" | "learned" | "bundled" | "commons";
  editable?: boolean;
  user_facing?: boolean;
  // User-only (2026-06): a `/<slash>` command withheld from the agent's retrieval.
  user_only?: boolean;
  slash?: string;
  // Full procedure body — present only on the single-skill detail (GET
  // /api/playbooks/:id); the list payload omits it to stay light.
  prompt_template?: string;
};

// One row from the knowledge store (knowledge/store.py chunks table), as the
// searchable Knowledge → Store view consumes it (ADR 0020).
export type KnowledgeChunk = {
  collection?: string;
  position?: number;
  id: number;
  heading: string;
  content: string;
  preview: string;
  domain: string;
  source: string | null;
  source_type: string | null;
  finding_type: string | null;
  created_at: string | null;
  // BM25/RRF relevance — the backend always sends it (null on plain listings).
  score?: number | null;
  // Tier (ADR 0041 / bd-2wu): "private" | "commons" — present only when the store is
  // layered (commons ∪ private); null otherwise. Drives the tier badge + promote/unshare.
  tier?: "private" | "commons" | null;
  // Typed memory (ADR 0108 D4/D7): what the row IS, when it enters the prompt, and
  // whether an operator has reviewed it. Absent/null on rows written before the
  // typed columns existed or on custom backends. `review_state` null reads as
  // "pending" (ADR 0108 D4) — the console draws the chip only when the backend
  // sends a value, so an old backend never shows a verdict it can't act on.
  memory_kind?: string | null;
  delivery_policy?: "always" | "retrieved" | "on_demand" | string | null;
  review_state?: ReviewState | string | null;
};

// One collection bucket from GET /api/knowledge/collections (ADR 0125 P2 slice 6) —
// the Knowledge browser's left rail. Chunks with no collection group under the
// knowledge_ingest default ("general"); `sources` counts distinct non-null sources
// and `last_ingested_at` is the newest chunk's created_at (null when none carry one).
// Agent memory never appears here — it lives in the separate memories table.
export type KnowledgeCollection = {
  collection: string;
  chunks: number;
  sources: number;
  last_ingested_at: string | null;
};

// Operator review verdict on a memory row (ADR 0108 D7). Agent-derived writes
// start `pending`; the operator confirms or rejects them from the console
// (POST /api/memory/chunks/{id}/review). `rejected` rows are kept for audit but
// leave delivery (D6); `pending` still delivers.
export type ReviewState = "confirmed" | "pending" | "rejected";

// One hot-memory row (GET /api/memory/hot): a knowledge chunk plus whether it's
// inside the CURRENT per-turn injection window (the newest ~100 domain="hot"
// chunks under the character budget). Absent on backends that predate the field
// (or custom stores without get_hot_memory_entries) → unknown; the console only
// draws the "not injecting" badge on an explicit `false`.
export type MemoryHotChunk = Omit<KnowledgeChunk, "id"> & { id: number | string; injecting?: boolean; store?: string };

// One core-memory row from the review-pass listing (GET /api/memory/memories,
// ADR 0125 P3) — the MemoryStore `MemoryEntry` serialized as JSON. The review tab
// is the operator's one-time pass over migrated/agent-written memories: keep, edit,
// forget, reject, and revert a wrong supersession. `legacy_domain` is set on rows the
// P2 boot migration carried over (the old chunk domain); `superseded_by` points at the
// row that retired this one (a subject consolidation), which the Revert action undoes.
// `already_shared` rides ONLY on profile-candidate rows (GET /api/memory/profile-candidates).
export type MemoryKind = "profile" | "standing" | "fact" | "decision";
export type MemoryRecord = {
  id: number;
  kind: MemoryKind | string;
  subject: string | null;
  heading: string | null;
  content: string;
  delivery: string;
  review_state: ReviewState | string;
  provenance: string;
  scope: string | null;
  legacy_domain: string | null;
  valid_from: string | null;
  superseded_by: number | null;
  expires_at: string | null;
  source_session: string | null;
  thread_id: string | null;
  invalidated_at: string | null;
  invalidation_reason: string | null;
  created_at: string;
  updated_at: string;
  already_shared?: boolean;
};

// Memory inspector (ADR 0069 D7) — the delivery-layer audit surface.

// How the <prior_sessions> digest is chosen each turn (`context.prior_sessions`,
// ADR 0108 D9). Absent on an older backend → treat as "newest".
export type MemoryDigestPolicy = "newest" | "relevant" | "off";

// One session-summary digest row (GET /api/memory/sessions) — the same
// derivation the <prior_sessions> digest injects, so the list can't drift
// from what the agent is actually told.
export type MemorySessionDigest = {
  session_id: string;
  timestamp: string;
  surface: string; // chat | background | a2a | …
  topic: string;
  message_count: number;
  size_bytes?: number;
  // Whether the agent is currently told about this session. Under `newest` that
  // is the digest window (the configured count, under the token cap, background:*
  // and the viewed chat's own summary excluded); under `off` it is false for
  // every row; under `relevant` the digest is re-chosen from each turn's query,
  // so the field is ABSENT. Absent on older backends too → unknown; only an
  // explicit `false` draws the "not in digest" badge.
  in_digest?: boolean;
  // True for the chat the operator is viewing: a session's own summary is never
  // a "prior" session in its own thread, so its `in_digest: false` means
  // "excluded by design", not "aged out of the window".
  is_active_session?: boolean;
  // Detail-only fields (GET /api/memory/sessions/{id}):
  trace_id?: string | null;
  rendered?: string; // the full render recall_session returns
};

// One per-model-call injection record (GET /api/memory/injections, ADR 0069 D6):
// which memory items entered which turn — the poisoning-forensics trail.
export type MemoryInjectionRow = {
  id: number;
  ts: string;
  session_id: string;
  digest_session_ids: string[];
  hot_chunk_ids: (number | string)[];
  rag_chunk_ids: number[];
  approx_tokens: number;
};

// The RESOLVED detail for one injection record (GET /api/memory/injections/{id}):
// the id arrays turned into their referenced content, grouped for the detail
// dialog. An item whose underlying chunk was pruned/deleted comes back
// `unavailable` (the dialog shows "no longer stored") rather than dropping it.
export type InjectionPastSession = { id: string; title: string | null };
export type InjectionMemoryItem = {
  id: number | string;
  heading: string | null;
  snippet: string | null;
  unavailable: boolean;
};
export type InjectionDocItem = {
  id: number;
  source: string | null;
  snippet: string | null;
  unavailable: boolean;
};
export type MemoryInjectionDetail = {
  ts: string;
  session_id: string;
  past_sessions: InjectionPastSession[];
  memories: InjectionMemoryItem[];
  docs: InjectionDocItem[];
  approx_tokens: number;
};

// History view (ADR 0125 D6) — the conversation `history` table (compaction
// archives, retired-thread summaries, background-job reports), its own
// HistoryStore. Surfaced ONLY in the Memory inspector's History tab; the
// Knowledge browser lists chunks only.
export type HistoryKind = "archive" | "summary" | "report";

// One per-session rollup row (GET /api/memory/history/sessions): the session's
// surface, date span (span_* plus the created_at range) and per-kind counts.
export type HistorySessionRow = {
  session_id: string;
  surface: string | null;
  span_start: string | null;
  span_end: string | null;
  first_at: string | null;
  last_at: string | null;
  total: number;
  kinds: { archive: number; summary: number; report: number };
};

// One search hit (GET /api/memory/history/search) — a bounded, redacted excerpt,
// kind-labelled. The query runs the same normalization `session_search` uses.
export type HistorySearchHit = {
  id: number;
  session_id: string;
  thread_id: string | null;
  surface: string;
  kind: HistoryKind;
  heading: string | null;
  span_start: string | null;
  span_end: string | null;
  created_at: string;
  excerpt: string;
};

// One full entry (GET /api/memory/history/entries/{id}) — the open-an-entry read.
export type HistoryEntry = {
  id: number;
  session_id: string;
  thread_id: string | null;
  surface: string | null;
  kind: HistoryKind;
  heading: string | null;
  content: string;
  span_start: string | null;
  span_end: string | null;
  created_at: string;
  namespace: string | null;
};

// The memory/history size split (GET /api/memory/stats): the chunk store (memory +
// knowledge) and history, each its own per-bucket count map, so the operator sees
// the real size of each.
export type MemoryStats = {
  memory: Record<string, number>;
  history: Record<string, number>;
};

// One captured model call (GET /api/prompts/*, #2243): the EXACT system prompt
// the call received — `system.stable` (the turn-stable prefix) + `system.context`
// (the volatile per-call tail); their concatenation is byte-for-byte what the
// model got — plus the call's real token usage.
export type PromptCallUsage = {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
};
// One labeled slice of the prompt (#2243 P2) — composer-annotated, in prompt
// order (stable prefix rows first, then the dynamic tail). approx_tokens is
// the server's chars/4 estimate.
export type PromptSection = {
  label: string;
  chars: number;
  approx_tokens: number;
  // "projected" (ADR 0108 D2/#3191) is the per-turn projection that replaced the
  // legacy "context" tail — both appear so pre- and post-#3188 captures render.
  scope: "stable" | "projected" | "context";
  // ADR 0108 D6 — the delivery budget shed part of this section (or all of it).
  // Absent means untouched; the server only stamps the truthy case.
  truncated?: boolean;
};
// The delivery budget in force for a call (ADR 0108 D6). `chars` is the ceiling,
// `used` what was delivered; `overflow` names what the budget dropped to fit.
// Null/absent when delivery was unbounded (no model window known, or budget_pct 0).
export type PromptBudget = {
  chars: number;
  used: number;
  overflow: { label: string; dropped_items: number; dropped_chars: number }[];
};
export type PromptCall = {
  call_index: number;
  // The owning A2A turn — "" on the /preview synthesis and pre-#2388 subagent
  // rows; optional for skew with servers predating the /prompt-dialog change.
  task_id?: string;
  ts: string;
  model: string;
  // wire_differs/wire (#2527): what the call ACTUALLY carried when a provider
  // transform changed it. wire_differs with an EMPTY wire = nothing reached the
  // wire at all (the #2519 failure class). Optional for pre-#2527 server skew.
  system: { stable: string; context: string; wire_differs?: boolean; wire?: string };
  // ADR 0108 D2 (#3191) — the per-turn projection as delivered. The legacy
  // `system.context` tail is empty on post-#3234 captures and on the preview,
  // so the readable prompt is stable + projected_context + context.
  projected_context?: string;
  // Optional for skew with pre-P2 servers; empty = captured unsegmented.
  sections?: PromptSection[];
  // ADR 0108 D6 — the ceiling this call composed under; null when unbounded.
  budget?: PromptBudget | null;
  // #2388 P3 — set on rows captured inside a subagent run; "" on main-loop calls.
  subagent_type?: string;
  // #2388 P3 — true on the speculative next-call preview (usage is all zeros).
  preview?: boolean;
  // #2388 P3 — the preview ran the dynamic layer WITHOUT a model call or an
  // injection-log write, so it is a projection of the next turn, not a record.
  speculative?: boolean;
  // #2527 — provider delivery note on the preview (how the text ships on this wire).
  delivery?: string;
  usage: PromptCallUsage;
};

// The `retention` block on GET /api/prompts/last (#3019). The snapshot store
// trims on BOTH caps per write, so the smaller one is the real window —
// `binding_cap` names the cap actually ending the window right now: "max_calls"
// = the row cap is discarding calls the day cap would have kept (retention_days
// is inert), "retention_days" = the oldest row has reached the age cutoff,
// "none" = nothing is being evicted yet — a store still filling under caps it
// has not reached, or both caps disabled. `effective_days` is how far back the
// store actually reaches. The two cap fields are what the instance has
// CONFIGURED, measured against `calls`/`*_ts`, which are what it really holds.
// Optional on the response: a pre-#3019 server sends no block, so treat its
// absence as "unknown", never as "not binding".
export type PromptRetention = {
  retention_days: number;
  max_calls: number;
  calls: number;
  oldest_ts: string;
  newest_ts: string;
  effective_days: number | null;
  binding_cap: "max_calls" | "retention_days" | "none";
};

// The /api/prompts/breakdown payload (#2843): what a session's HISTORY is made
// of — checkpoint-sized categories (tool args counted exactly once), per-tool
// totals, and the biggest single blocks. Token figures are chars//4 estimates.
export type PromptBreakdown = {
  total_est_tokens: number;
  message_count: number;
  categories: Record<string, number>;
  tool_call_args: Record<string, number>;
  tool_results: Record<string, { est_tokens: number; calls: number }>;
  top_blocks: { est_tokens: number; kind: string; preview: string }[];
};

// The /api/prompts/{task_id} payload (#2388 P3: subagents + prev are additive;
// optional for skew with older servers).
export type PromptTaskResponse = {
  enabled: boolean;
  calls: PromptCall[];
  subagents?: PromptCall[];
  prev?: PromptCall | null;
};

// Delegate registry (ADR 0025) — the agents & endpoints the agent can talk to.
export type DelegateFieldSpec = {
  key: string;
  label: string;
  kind: string; // text | secret | args | path | number | textarea | select | envmap
  required: boolean;
  help: string;
  placeholder: string;
  options: string[];
  default?: unknown;
  // Backend-declared tier: the form collapses these behind "Advanced". Optional so an
  // older server (or a fork whose adapter predates the field) just renders everything
  // inline, exactly as before.
  advanced?: boolean;
};
export type DelegateTypeSpec = { type: string; label: string; blurb: string; fields: DelegateFieldSpec[] };
// A known ACP coding agent from the canonical backend catalog (/api/acp-agents) — the
// single source for the Delegates picker + the setup wizard's runtime choices.
export type AcpAgent = { id: string; label: string; command: string; args: string[] };
export type DelegateProbe = { ok: boolean | null; latency_ms?: number; error?: string; detail?: string; checked_at?: number };
// Outcome of the last REAL dispatch, which is a different question from `health`: the
// prober only asks whether the delegate is reachable (for acp, just the ACP handshake),
// so a coder that launches fine but fails every session shows a green dot.
export type DelegateDispatch = { ok: boolean; at: number; error?: string };
export type DelegateView = {
  name: string;
  type: string;
  description: string;
  configured: boolean;
  error: string | null;
  has_secret: boolean;
  // True when any per-row env secret is stored (#2114) — the form shows those rows
  // set-but-masked. The masked env values come back as "***" in the `env` map.
  has_env_secrets?: boolean;
  /** "host" = fleet-shared (the box's host-config.yaml, hub-managed, every member sees it);
   *  "agent" = this instance's own entry (ADR 0105). Absent on pre-0105 hosts → agent. */
  scope?: "host" | "agent";
  /** This agent-scoped entry hides a same-name fleet-shared one — deleting it reveals that. */
  shadows_host?: boolean;
  health?: DelegateProbe;
  last_dispatch?: DelegateDispatch;
  [key: string]: unknown;
};

// Fleet (ADR 0042) — many workspace agents on one host, switchable in place.
export type FleetAgent = {
  name: string; // the [A-Za-z0-9-_] addressing handle (control plane accepts it beside `id`)
  /** Verbatim display name (#2520) — free-form UTF-8; render `label ?? name` everywhere
   *  user-facing. Absent from pre-upgrade records, so keep the fallback. */
  label?: string;
  id: string;
  port: number;
  pid: number | null; // null when stopped
  running: boolean;
  bundle: string; // "" for a Basic agent
  /** null = a registered remote with no URL — never reachable (#3018). */
  a2a?: string | null; // the agent's own A2A endpoint (focus-independent)
  host?: boolean; // the instance serving this console — can't be stopped/removed from itself
  // Only ever set on the `host` entry, by the instance itself: this instance is a workspace
  // member SPAWNED by another hub's supervisor (its instance root carries a workspace.yaml).
  // Consoles reaching a member directly use it to gate hub-only affordances (#1708).
  member?: boolean;
  remote?: boolean; // a REMOTE member (ADR 0042 §I) — proxied by URL, no start/stop from here
  url?: string; // the remote member's base URL
  // App version (pyproject [project].version). Always set on the host (hub) entry;
  // for a remote member it's the last-probed value ("" until the first probe lands).
  // The console flags hub↔remote skew — the proxied /api/* surface has no other versioning.
  version?: string;
  /** A remote member's token verdict (ADR 0113 D5) — never the token itself. `ok`: the
   *  remote accepts the stored bearer; `rejected`: it refused it (revoked/rotated → re-pair);
   *  `open`: it answers without any token (the stored one is unverifiable, and not needed);
   *  `unknown`: not probed yet; `none`: no token stored. Absent on local members and on hubs
   *  that predate pairing. */
  auth?: RemoteAuth;
  // ── switcher metadata (fleet-switcher spec, docs/design/fleet-switcher-groups.md) ──
  // Stored with the fleet roster (hub, shared by every browser); all optional, so an older
  // hub that predates groups still returns today's flat shape and nothing here breaks.
  /** The `FleetGroup.id` this agent is assigned to. Ignored (and omitted) when `remote` —
   *  remote agents are grouped automatically by their machine. A group id no current group
   *  has is treated as ungrouped (the server omits it). */
  group?: string | null;
  /** Pinned to the top of the switcher. */
  pinned?: boolean;
  /** ISO time the pin was set — gives the Pinned section its order (oldest pin first). */
  pinned_at?: string;
  /** Remote only: the paired machine's display name (falls back to the url host) — the
   *  badge each row in the switcher's single "Remote" section carries. */
  machine?: string;
};

/** See `FleetAgent.auth`. */
export type RemoteAuth = "ok" | "rejected" | "unknown" | "none" | "open";

/** An operator-defined switcher section (fleet-switcher spec). Stored with the fleet roster;
 *  array order on `FleetStatus.groups` is the switcher display order. The `id` is stable — a
 *  rename never changes it, and each `FleetAgent.group` points at it by id. */
export type FleetGroup = { id: string; name: string };

// The focused agent is the URL slug now (ADR 0042 slug routing) — no server-side 'active'.
// `groups` is the operator's switcher group list in display order (absent/[] on an older hub).
export type FleetStatus = { agents: FleetAgent[]; groups?: FleetGroup[] };

// Member diagnostics contract (#3168) — the two read-only, operator-tier, redacted,
// bounded reads every member serves under /api/diagnostics/*, reached for an arbitrary
// member through the hub's /agents/<slug>/* proxy. The console's Fleet Room drawer (#3169)
// renders these; the server owns the bounds and redaction, so the client only presents them.

// GET /api/diagnostics/logs — a bounded tail of the member's in-process log ring.
// `enabled:false` is a DELIBERATE state, not an error: an unconfigured buffer (a library
// embedding) or an operator opt-out (`LOG_BUFFER_LINES=0`) — `note` says which. When
// enabled, `returned` lines are the already-bounded slice of a ring of size `capacity`;
// `note` may also flag a clamped `lines=` request.
export type DiagnosticsLogs = {
  enabled: boolean;
  capacity: number;
  returned: number;
  lines: string[];
  note?: string;
};

// One trimmed history message / artifact of an inspected task. `text` is capped server-side;
// a hit is reported via the task's `truncated` list rather than by silently cutting.
export type DiagnosticsTaskMessage = { role: string | null; message_id: string | null; text: string };
export type DiagnosticsTaskArtifact = { artifact_id: string | null; name: string | null; text: string };

// GET /api/diagnostics/tasks/{task_id} — one exact A2A task, summarized. `truncated` names
// the fields the server capped (history / artifacts / accumulated_text / status_message);
// `malformed` names columns it couldn't parse (a partial answer beats a 500 for an operator
// who is here because something is already broken). Both are surfaced, never hidden.
export type DiagnosticsTask = {
  task_id: string | null;
  context_id: string | null;
  state: string | null;
  status_message: string;
  last_updated: string | null;
  history: DiagnosticsTaskMessage[];
  artifacts: DiagnosticsTaskArtifact[];
  accumulated_text: string;
  truncated: string[];
  malformed: string[];
};

// Another protoAgent found on the box / LAN (ADR 0042 §I) — a candidate remote delegate.
/** A protoAgent found by `GET /api/fleet/discover` (loopback, tailnet, mDNS). Never a
 *  member: the route drops every registered remote, so a discovered agent is by definition
 *  unpaired (ADR 0113 D9) — its primary action is Pair…. `url` is its base URL (no `/a2a`);
 *  `name` is its agent-card name, or `host:port` when the card had none. */
export type DiscoveredAgent = { name: string; url: string; host: string; port: number };

export type Archetype = {
  id: string; // "basic"/"custom", or a bundle id e.g. "project-manager-archetype"
  label: string;
  icon: string; // lucide-react icon name
  blurb: string;
  bundle: string | null; // null = Basic; else the bundle git URL
  soul: string; // base SOUL.md the wizard seeds when this archetype is picked ("" = none)
  // Picker placement (ADR 0042): "standard" (the default when the field is absent) renders
  // inline in the RadioCardGroup as today; "advanced" files the card under the picker's
  // collapsed "Advanced (N)" section (both the setup wizard's persona step and the fleet
  // new-agent panel). The server normalizes catalog + bundle self-registrations to one of the
  // two, so a missing tag arrives as "standard" — kept optional for older backends.
  tier?: "standard" | "advanced";
  // Host capabilities the archetype needs to be USEFUL (#2186 follow-on) — e.g.
  // "python_runtime" (cowork's document skills route through execute_code, which on
  // the desktop app needs the managed CPython). The picker warns at choose-time when
  // a requirement isn't provisioned. Optional: absent on older hosts.
  requires?: string[];
  // Tool names the archetype's persona assumes exist (#2277). Forwarded verbatim on
  // create so the member persists them to workspace.yaml and warns at boot when its
  // bound toolset doesn't cover the contract. Optional: absent on older hosts.
  requires_tools?: string[];
  // A catalog `held` entry — an archetype still being tested. Only served on the opt-in
  // `GET /api/archetypes?include_held=1` (Settings ▸ New agent ▸ Advanced ▸ "Show preview
  // archetypes"); the picker badges it "Preview".
  held?: boolean;
  // The tag / branch / SHA a "From a bundle URL" archetype is pinned to — rides the create
  // as `ref`. Absent on catalog rows (they install the bundle's default branch).
  ref?: string;
};

// GET /api/archetypes/from-url — an uncatalogued bundle peeked by URL: its archetype row
// (shaped like an /api/archetypes entry), the same bundle peek /preview serves, and whether
// the source is official/acked (`trusted`, ADR 0071 D3) with its normalized display form.
export type ArchetypeFromUrl = ArchetypePreview & {
  archetype: Archetype;
  trusted: boolean;
  source: string;
};

// What an archetype's bundle would set up — the read-only pre-install peek
// served by GET /api/archetypes/{id}/preview. `bundle: null` = code-free persona.
export type ArchetypePreviewMember = {
  id: string | null;
  builtin: boolean;
  ref?: string | null;
  url?: string | null;
  name?: string;
  version?: string;
  description?: string;
  requires_pip?: string[];
  capabilities?: Record<string, unknown>;
  views?: string[];
  skills?: { name: string; description: string }[];
  error?: string; // member unreachable — the rest of the preview still renders
};
export type ArchetypePreview = {
  id: string;
  bundle: {
    kind: "bundle" | "plugin";
    id?: string;
    name?: string;
    description?: string;
    verified_against?: string;
    enabled?: string[];
    // Plugins the bundle's config switches off (`config.plugins.disabled`). Absent on older hosts.
    disabled?: string[];
    members: ArchetypePreviewMember[];
    // What the bundle will ask the operator to fill (#2041): catalog-shaped MCP servers
    // (each with `${input}` placeholders + their `inputs` spec) and the standalone secrets
    // it declares. Surfaced up front so the preview can show them and the new-agent
    // Configure step can collect them WITHOUT installing (read-only peek).
    mcp?: McpCatalogEntry[];
    secrets?: McpCatalogInput[];
    // The bundle's declared config_inputs prompts (#2934) — plugin config keys the
    // Configure step collects and the install writes at their dotted paths.
    config_inputs?: BundleConfigInput[];
  } | null;
};

// Developer flags (ADR 0068) — the /api/flags payload the Developer panel renders.
export type FlagTier = "off" | "dev" | "beta" | "on";
export type FlagChannel = "prod" | "beta" | "dev";
export type FlagInfo = {
  id: string;
  description: string;
  tier: FlagTier;
  owner: string;
  remove_by: string;
  enabled: boolean; // server-resolved (before any device-local override)
  /** `env`: pinned by PROTOAGENT_FLAG_<ID>, the panel can't change it. `override`: stored
   *  on this agent by the Developer panel. `channel`: the tier's default for the channel. */
  source: "channel" | "env" | "override";
  /** What the channel alone would give. Absent from a server older than stored overrides. */
  default?: boolean;
};
export type FlagsPayload = { channel: FlagChannel; flags: FlagInfo[] };

// A recorded SOUL.md persona snapshot (#1691). `saved_at` is ISO-8601 UTC (or "" if
// unparseable); `is_current` marks the one whose text matches the live persona.
export type SoulVersion = {
  id: string;
  saved_at: string;
  size: number;
  preview: string;
  is_current: boolean;
};

// Managed Node runtime (ADR 0085) — the /api/runtime/node payload. `source` is which
// Node would actually launch npx today (a user's own install wins over a managed one);
// `install` tracks any in-flight provisioning the card polls.
export type NodeRuntimeStatus = {
  source: "system" | "managed" | null;
  version: string | null;
  bin_dir: string | null;
  managed: boolean;
  managed_version: string | null;
  system: boolean;
  supported: boolean;
  target_version: string;
};

export type NodeInstallState = {
  state: "idle" | "running" | "done" | "error";
  pct: number;
  message: string;
  error: string | null;
};

export type NodeRuntimePayload = { node: NodeRuntimeStatus; install: NodeInstallState };

// Managed Python runtime (ADR 0094) — the execute_code child interpreter on the packaged
// desktop app. `needed` is whether THIS backend would use it (frozen builds only — source
// runs spawn their own interpreter, so the card stays hidden there); the baseline flags
// track the document libraries pip-installed into the runtime's own site-packages.
// The install-progress shape is shared with the Node runtime (same endpoint contract).
export type PythonRuntimeStatus = {
  needed: boolean;
  managed: boolean;
  managed_version: string | null;
  exe: string | null;
  baseline_installed: boolean;
  baseline_current: boolean;
  supported: boolean;
  target_version: string;
};

export type PythonRuntimePayload = { python: PythonRuntimeStatus; install: NodeInstallState };

// The verifier catalog (`GET /api/verifiers`, ADR 0028/0067) — every verifier a goal or
// watch can use, from every source, enumerated from the LIVE server registries. `source`
// distinguishes the built-in types from plugin-contributed checks so a chooser can group and
// attribute them; `plugin_checks` is empty when nothing registers one.
export type VerifierType = { value: string; description: string; source: "core" };
export type VerifierPluginCheck = {
  name: string; // `<plugin-id>:<check>` — namespaced by the registry, so collision-free
  plugin_id: string;
  description: string;
  source: "plugin";
};
export type VerifierCatalog = { types: VerifierType[]; plugin_checks: VerifierPluginCheck[] };
