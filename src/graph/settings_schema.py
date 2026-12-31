"""Settings schema — the single source of truth for the operator console's
generic Settings UI.

Each :class:`Field` maps a YAML path (``key``, e.g. ``compaction.enabled``) to
the ``LangGraphConfig`` attribute that holds its live value (``attr``), plus the
metadata the UI needs to render an input and tell the user whether a change
applies on save (hot-reload) or needs a process ``restart``.

The write path reuses ``_apply_settings_changes`` (validate → persist → reload),
so this module only has to: describe fields, read current values, and turn the
flat ``{key: value}`` payload the UI sends back into the nested dict the YAML
writer expects.
"""

from __future__ import annotations

import sys

from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any

from graph.turn_liveness import MIN_STALL_TIMEOUT_S, PROGRESS_MIN_INTERVAL_S
from runtime.acp_agents import acp_runtime_options


@dataclass
class Field:
    key: str  # dotted YAML path, e.g. "model.temperature"
    attr: str  # LangGraphConfig attribute holding the value
    label: str
    type: str  # string|text|number|bool|select|string_list|model_chain|secret|path
    section: str
    description: str = ""
    # Technical detail (config keys, file names, ADR numbers) the console shows behind
    # an Info button, NOT as visible text. Emitted as `info` only when set.
    info: str = ""
    restart: bool = False  # True = needs a full process restart (not hot-reload)
    options: list[str] = field(default_factory=list)
    options_source: str = ""  # "models" → filled dynamically by the endpoint
    # Plain-language text for a `select`'s options: {stored value: what the console
    # shows}. The STORED value stays the option itself (so configs, validation and older
    # consoles are untouched); only the picker's visible text changes. Emitted as
    # `option_labels` only when set; an option with no entry shows its raw value.
    option_labels: dict[str, str] = field(default_factory=dict)
    minimum: float | None = None
    maximum: float | None = None
    # Conditional visibility (#963): {"key": "<sibling field key>", "equals": <value>}
    # — or {"key", "in": [...]}, or just {"key"} for "is truthy". The console hides
    # this field until the named sibling's *current form value* satisfies it (reactive
    # to the in-form value, not just the saved one). The sibling key is the full dotted
    # path for core fields; plugin specs may use the short key (resolved at build time).
    depends_on: dict | None = None
    # Cascade layer this field's shared default lives at (ADR 0047). "agent" (the
    # leaf) by default; "host" = box-shared default in host-config.yaml. Git-style
    # advisory — a field is always overridable at a lower layer, so this only sets
    # the home/default layer + where the settings UI writes it. No "app" value: the
    # App layer is the dataclass defaults (no writable file).
    scope: str = "agent"
    # What an empty field shows in its input (#5812) — the effect of leaving it blank, in
    # the operator's words ("This computer's timezone"), so an unset field needs no badge.
    placeholder: str = ""
    # Keep the field in FIELDS (so it round-trips through config_to_dict / the YAML
    # writer) but DON'T render it in the generic Settings UI — for a key a dedicated
    # panel already owns. `build_schema` skips it; `config_to_dict` keeps it. (#1076)
    ui_hidden: bool = False
    # What a `type: "path"` field points at — "dir" (default) or "file". The console
    # renders the same text input plus a Browse… button opening the server-side picker
    # (/api/fs/browse), and this says whether picking ENDS on a folder or a file. Typing
    # a path is the one input method that can't tell you it doesn't exist, and a bad
    # path here is expensive (an unusable work folder unbinds the whole fs toolset), so
    # the picker is the point. Value stays a plain string — `path` is a rendering hint,
    # nothing downstream treats it differently.
    path_kind: str = "dir"
    # A `type: "path"` field that holds SEVERAL paths. The console renders one row per
    # path (each with its own Browse…, plus Add / Remove) instead of one text box. The
    # stored value is STILL a plain string — the entries joined with "\n" — so existing
    # configs, older cores (which ignore the flag and show the single box) and readers
    # that split on commas/newlines all keep working. A rendering hint, like path_kind.
    multiple: bool = False
    # ADR 0121 D4: a key that decides WHO CAN GET IN (auth tokens, the bind) or the tool
    # sandbox boundary (allow_run, egress). A ``device``-scope caller (a paired phone) is
    # refused a write to it at the config write path — see `credential_plane_keys`, which
    # also matches whole sections by prefix (`CREDENTIAL_PLANE_SECTIONS`).
    credential_plane: bool = False
    role: str = ""
    subhead: str = ""
    inherits: str = ""


# ACP coding-agent choices, offered as the main-brain runtime AND as model overrides for the
# auxiliary slots (aux / goal-eval / compaction). Derived from the canonical catalog
# (runtime/acp_agents.py) so the list lives in exactly one place.
ACP_MODEL_OPTIONS = acp_runtime_options()

# model.provider dropdown suggestions (ADR 0097): the gateway default plus the native
# OAuth-subscription providers. Dynamic (options_source="providers"), so validate_flat
# does NOT enforce it — a custom gateway provider label still saves.
_PROVIDER_OPTIONS = ["openai", "anthropic-oauth", "openai-codex"]

# Model-role slots that accept a SCALAR (a chain of one) or an ordered LIST (ADR 0133 D1).
# They render as ``model_chain`` but — unlike a genuine list field
# such as routing.fallback_models / model.favorites — a bare string stays valid on save, so a
# legacy scalar value still round-trips through the write path. ``validate_flat`` and the
# config drift guard both key off this set. Blank defaults stay strings (no behavior change);
# the config layer resolves the real chain via ``graph.config.role_chain``.
MODEL_ROLE_CHAIN_KEYS: frozenset[str] = frozenset(
    {
        "model.name",
        "soul.drift.judge.model",
        "routing.aux_model",
        "compaction.model",
        "goal.eval_model",
        "memory.select_model",
        "memory.harvest_model",
        "memory.facts_model",
        "memory.gist_model",
        "knowledge.image_describe_model",
    }
)


# Ordered registry. Section order here is the order the UI renders groups in.

# The OS mechanism behind runtime.autostart_on_boot, per sys.platform (infra/autostart).
_AUTOSTART_INFO = {
    "darwin": "Installs or removes a macOS LaunchAgent.",
    "linux": "Installs or removes a systemd user unit. Run `loginctl enable-linger` once to also start it "
    "before you sign in.",
    "win32": "Installs or removes a Task Scheduler task that runs when you sign in.",
}

FIELDS: list[Field] = [
    # ── Model & runtime — "what drives this turn, and on what model?" ────────────
    # agent_runtime leads (ADR 0033 D1, amended 2026-07-16): the runtime is presented WITH the
    # model, not in a separate section, because it decides whether a gateway model + key is even
    # required — an `acp:*` runtime with no gateway is valid (create_llm's ACP-only fallback),
    # while `native` needs a real key. Keeping the two in one section puts the runtime selector
    # and the api_key it may require on the same screen. The axes stay separate in config +
    # resolution; this is grouping only.
    # DEPRECATED as a selectable runtime (2026-08-11, Josh's call): ACP survives for
    # the delegate_to pattern only (ADR 0025 delegates); ACP-as-the-brain is no longer
    # offered. ui_hidden (the goal.enabled precedent): the field stays in FIELDS so a
    # legacy `agent_runtime: acp:<agent>` config round-trips, keeps running, and the
    # wizard's explicit `agent_runtime: "native"` write (the escape hatch back) still
    # validates — the UI just never offers the choice again.
    Field(
        "agent_runtime",
        "agent_runtime",
        "Agent runtime",
        "select",
        "Model & runtime",
        "Deprecated — ACP as the main runtime is no longer offered (delegates keep ACP). "
        "Legacy acp:<agent> values keep working; native is the supported brain.",
        options_source="runtime",
        ui_hidden=True,
    ),
    Field(
        "operator_mcp.tools",
        "operator_mcp_tools",
        "Restrict tools for the ACP brain",
        "string_list",
        "Model & runtime",
        "Deprecated with the ACP runtime — only meaningful for a legacy acp:<agent> brain; ignored by native.",
        ui_hidden=True,  # rides the agent_runtime deprecation above; YAML still honored
    ),
    Field(
        "model.name",
        "model_name",
        "Primary model",
        "string_list",
        "Model & runtime",
        "The main reasoning model, or an ordered fallback chain (ADR 0133) — the primary, then "
        "each fallback in turn (the legacy routing.fallback_models tail still appends). A single "
        "entry is the ordinary case. Names its connection, like every other slot (ADR 0106).",
        # Qualified, cross-connection options — the lead model is no longer special
        # (ADR 0106). It used to draw from `models`, the bare list of ONE provider's ids,
        # because the main model belonged to `model.provider` by definition; now it can
        # name any registered connection, so it reads the same source the other slots do.
        options_source="slot_models",
        scope="host",
    ),
    # ── replaced by Settings ▸ Model ▸ Connections (ADR 0106) ──────────────────
    # Kept in FIELDS so they still round-trip through config_to_dict, the YAML writer
    # and /api/settings — forks, snapshot import and the fleet Host layer read them —
    # but no longer RENDERED: the Connections panel owns endpoints and keys now, and
    # showing both made the page contradict itself (it says there is no default to
    # switch between, then offered a Provider dropdown). Removed no earlier than
    # v0.152.0, with the config attributes they mirror.
    Field(
        "model.provider",
        "model_provider",
        "Provider",
        "select",
        "Model & runtime",
        "Superseded by Connections (ADR 0106) — a model slot names its own connection.",
        scope="host",
        # Dynamic (not a strict enum) so a custom gateway provider label still validates.
        options_source="providers",
        ui_hidden=True,
    ),
    Field(
        "model.api_base",
        "api_base",
        "API base URL",
        "string",
        "Model & runtime",
        "Superseded by Connections (ADR 0106) — set a connection's base URL there.",
        scope="host",
        ui_hidden=True,
        # Where every prompt is sent: re-aiming it is the outbound half of the boundary, like egress.
        credential_plane=True,
    ),
    Field(
        "model.api_key",
        "api_key",
        "API key",
        "secret",
        "Model & runtime",
        "Superseded by Connections (ADR 0106) — set a connection's key there.",
        ui_hidden=True,
    ),
    Field("model.temperature", "temperature", "Temperature", "number", "Model & runtime", minimum=0, maximum=2),
    Field("model.max_tokens", "max_tokens", "Max output tokens", "number", "Model & runtime", minimum=1),
    # Named generation profiles (ADR 0128 S1a) — a dict-of-dicts structured value the
    # generic Settings inputs can't express: there's no "dict" control, so it would fall
    # through to a text box rendering "[object Object]" and save a string that
    # _parse_generation_profiles then drops, wiping every configured profile. So it's
    # ui_hidden and edited as structured config (YAML / the config CLI), like
    # chat.starter_prompts above. It stays in FIELDS so it still round-trips through
    # config_to_dict / the YAML writer and `config explain` can still report its source.
    Field(
        "model.profiles",
        "model_profiles",
        "Generation profiles",
        "dict",
        "Model & runtime",
        "Named partial generation settings (ADR 0128). No profiles or budgets are supplied by default.",
        ui_hidden=True,
    ),
    Field(
        "model.thinking",
        "thinking",
        "Thinking mode",
        "select",
        "Model & runtime",
        "Reasoning models on an OpenAI-compatible gateway (e.g. DeepSeek) can toggle their "
        "thinking/reasoning step. Blank = inherit the provider default. Note: with thinking on, "
        "DeepSeek ignores temperature / top-p / penalties.",
        options=["", "enabled", "disabled"],
    ),
    Field(
        "model.reasoning_effort",
        "reasoning_effort",
        "Reasoning effort",
        "select",
        "Model & runtime",
        "How hard a reasoning model thinks. Blank = inherit the provider default. DeepSeek maps "
        "low/medium to high and treats max as the ceiling; the OpenAI o-series uses these directly.",
        options=["", "low", "medium", "high", "max"],
    ),
    Field(
        "model.vision",
        "model_vision",
        "Vision (native images)",
        "bool",
        "Model & runtime",
        "Turn on when the primary model accepts images (e.g. protolabs/fast, protolabs/smart). "
        "Chat then sends attached images straight to the model as native multimodal parts "
        "instead of through the extraction pipeline.",
        restart=True,
    ),
    Field(
        "model.image_max_side",
        "image_max_side",
        "Image max size (px)",
        "number",
        "Model & runtime",
        "Images a tool returns or you attach are downscaled so their longest side is at most "
        "this many pixels before they enter the conversation (1568 is Anthropic's recommended "
        "size). Capped at 2000: a larger image in the history makes every later request fail "
        "once the conversation holds more than 20 images.",
        minimum=64,
        maximum=2000,
    ),
    Field(
        "model.max_images_per_request",
        "max_images_per_request",
        "Max images per request",
        "number",
        "Model & runtime",
        "At most the newest N images in the conversation are sent with each model request; "
        "older ones are replaced by a short '[image omitted: …]' note, so long visual "
        "sessions stay within the provider's request limits. Over the cap, the oldest are "
        "omitted in batches of N/2 so the prompt cache survives between batches. 0 = no count cap.",
        minimum=0,
    ),
    Field(
        "model.strip_prior_turn_thinking",
        "strip_prior_turn_thinking",
        "Drop earlier turns' thinking",
        "bool",
        "Model & runtime",
        "For a Claude subscription: send each request without the thinking from completed earlier turns. "
        "Otherwise, Claude 5.5 models resend, and charge for, every earlier turn's thinking as input. The "
        "current turn keeps its thinking. Earlier turns keep their text and tool calls.",
        info="Provider: anthropic-oauth.",
    ),
    Field(
        "model.max_iterations",
        "max_iterations",
        "Max tool iterations",
        "number",
        "Model & runtime",
        "Hard cap on the agent loop per turn.",
        minimum=1,
    ),
    Field(
        "model.turn_stall_timeout_seconds",
        "turn_stall_timeout_seconds",
        "Turn stall timeout (s)",
        "number",
        "Model & runtime",
        "Stop a turn after this many seconds without any output, rather than leave chat waiting forever. This "
        "does not limit the total time: a turn that keeps sending output can run as long as needed. Increase "
        "this if a working but silent step stops too soon. Set 0 to turn this off. Otherwise use at least 15 "
        "seconds. Workflows and helper agents report progress every 5 seconds, so a shorter timeout could "
        "stop working tasks. Lower saved values are raised to 15 seconds with a warning.",
        info="The saved setting is in config.yaml. Progress comes from /workflow and /<subagent> runs.",
        minimum=0,
    ),
    # Round governance (#2710, ADR 0101 D8) — sits with the other per-turn
    # budgets (max_iterations / stall timeout).
    Field(
        "model.round_nudge_after",
        "round_nudge_after",
        "Re-grounding nudge (rounds)",
        "number",
        "Model & runtime",
        "Model rounds into a turn before ONE re-check-your-plan note is injected — long "
        "runs decay adherence to standing instructions. 0 disables.",
        minimum=0,
    ),
    Field(
        "model.round_hard_cap",
        "round_hard_cap",
        "Round hard cap",
        "number",
        "Model & runtime",
        "End the turn and report progress after this many model rounds. Set 0, the default, to turn this "
        "limit off. The maximum tool iterations still prevent runaway turns. Goal-driven turns also use Goal "
        "mode → Max rounds per goal turn. If both round limits are set, the smaller applies.",
        info="The tool-iteration backstop is model.max_iterations.",
        minimum=0,
    ),
    Field(
        "model.empty_retry_lead",
        "empty_retry_lead",
        "Retry empty lead turns",
        "bool",
        "Model & runtime",
        "Give the main agent one extra try, with thinking off, when a turn ends with no tool call and almost "
        "no text because it reached the output limit or used its output for thinking. Every helper agent "
        "already retries this way. The main agent retries only when this is on. Off by default.",
    ),
    # ── In-flight limiter (ADR 0115 D2, #3760) ────────────────────────────────
    # Per-lane caps on concurrent model calls made IN THIS PROCESS. Off by default,
    # hot-reloadable, agent-scoped — a box-wide (host) default would silently hand
    # each process N slots, so per-process sizing is the explicit contract.
    Field(
        "model.max_inflight",
        "llm_max_inflight",
        "Max in-flight model calls",
        "number",
        "Model & runtime",
        "Limit simultaneous calls to each model connection in this agent's process. Set 0, the default, for "
        "no limit. This is not a combined limit for this computer. Set each agent's limit so the total stays "
        "within the gateway's capacity.",
        info="A lane is a resolved endpoint and model pair. Each process has its own budget.",
        minimum=0,
    ),
    Field(
        "model.inflight_queue_timeout",
        "llm_inflight_queue_timeout",
        "In-flight queue timeout (s)",
        "number",
        "Model & runtime",
        "How long a model call may wait when all its connection's slots are busy. This is separate from the "
        "request timeout, which starts after a slot becomes available. The wait is kept shorter than the turn "
        "stall timeout, so a queued turn reports a queue error rather than a stall. Applies only when the "
        "simultaneous-call limit is above 0.",
        info="The request timeout is request_timeout; the simultaneous-call limit is model.max_inflight.",
        minimum=0,
    ),
    Field(
        "model.inflight_interactive_reserve",
        "llm_inflight_interactive_reserve",
        "Interactive reserved slots",
        "number",
        "Model & runtime",
        "Reserve model-call slots for work you are watching, so background work cannot take the last one. The "
        "reserve cannot exceed the simultaneous-call limit minus one, leaving at least one slot for "
        "background work. Each agent process has its own reserve. Applies only when the limit is on.",
        info="The limit is model.max_inflight.",
        minimum=0,
    ),
    # ── Favorite models (#1957) ──────────────────────────────────────────────
    Field(
        "model.favorites",
        "model_favorites",
        "Favorites",
        "string_list",
        "Favorite models",
        "Models offered, in this order, when you switch models in chat with /model, instead of the gateway's "
        "full list. Add, remove and reorder them here. Leave empty to show every gateway model. To pin a "
        "model from another connection, put the connection name first, such as "
        "anthropic-oauth:claude-sonnet-5.",
        options_source="slot_models",
    ),
    # ── Routing ──────────────────────────────────────────────────────────────
    Field(
        "routing.aux_model",
        "aux_model",
        "Auxiliary (fast) model",
        "string_list",
        "Routing",
        "Cheap/fast alias for summarization, goal-verification, and subagents — a single model or "
        "an ordered fallback chain (ADR 0133). Blank = use the main model. Prefix another provider "
        "to send these calls there instead — e.g. gateway:protolabs/fast, openai-codex:gpt-5.6-sol.",
        options_source="slot_models",
        scope="host",
    ),
    Field(
        "routing.fallback_models",
        "routing_fallback_models",
        "Fallback models",
        "string_list",
        "Routing",
        "Retried in order when the primary model errors. Prefix a provider to degrade "
        "ACROSS lanes — e.g. gateway:protolabs/coder as the fallback for a subscription model.",
        options_source="slot_models",
        scope="host",
    ),
    # ── Context compaction ───────────────────────────────────────────────────
    Field(
        "compaction.enabled",
        "compaction_enabled",
        "Enable compaction",
        "bool",
        "Compaction",
        "Summarize old history near the context limit.",
    ),
    Field(
        "compaction.trigger",
        "compaction_trigger",
        "Trigger",
        "string",
        "Compaction",
        "Choose a share of the model's context window, a token count, or a message count. A share requires a "
        "known context-window size.",
        info="Value formats: fraction:0.8, tokens:120000, or messages:80.",
    ),
    Field(
        "compaction.max_tokens",
        "compaction_max_tokens",
        "Token ceiling",
        "number",
        "Compaction",
        "Summarize history when it reaches this token count or the chosen trigger, whichever comes first. "
        "This prevents a model with a one-million-token window from waiting until 800,000 tokens. Set 0 for "
        "no separate ceiling.",
        minimum=0,
    ),
    Field(
        "compaction.system_thread_max_tokens",
        "compaction_system_thread_max_tokens",
        "System-thread token ceiling",
        "number",
        "Compaction",
        "Use a lower token ceiling for background system conversations, such as scheduled activity checks. "
        "Summarize when this ceiling or the chosen trigger is reached, whichever comes first, to keep their "
        "context small. Chat conversations are unaffected. Set 0 for no separate background ceiling.",
        info="Applies only to system:* threads, including system:activity.",
        minimum=0,
    ),
    Field(
        "compaction.keep_messages",
        "compaction_keep_messages",
        "Keep last N messages",
        "number",
        "Compaction",
        minimum=1,
    ),
    Field(
        "compaction.model",
        "compaction_model",
        "Summarizer model",
        "string_list",
        "Compaction",
        "A single model or an ordered fallback chain (ADR 0133). Blank = routing.aux_model, then the main model.",
        options_source="slot_models",
    ),
    # In-history tool-result pruning (#2782, ADR 0101 D3) — same category as
    # compaction: it is the near-lossless step that runs before summarization.
    Field(
        "pruning.enabled",
        "pruning_enabled",
        "Prune old tool results",
        "bool",
        "Compaction",
        "At context pressure, rewrite older tool results to head+tail stubs before summarization is considered.",
    ),
    Field(
        "pruning.at_fraction",
        "pruning_at_fraction",
        "Pruning trigger (fraction of window)",
        "number",
        "Compaction",
        "0.6 = prune at 60% of the model's context window (before compaction's 0.8 valve).",
        minimum=0.05,
        maximum=1.0,
    ),
    Field(
        "pruning.keep_messages",
        "pruning_keep_messages",
        "Never prune the last N messages",
        "number",
        "Compaction",
        minimum=0,
    ),
    Field(
        "pruning.min_chars",
        "pruning_min_chars",
        "Minimum result size to prune (chars)",
        "number",
        "Compaction",
        minimum=2000,
    ),
    # ── Goal mode ────────────────────────────────────────────────────────────
    # Goal mode is always on (config default True). The on/off toggle is hidden from
    # the Settings UI; the field stays in FIELDS so existing configs round-trip and the
    # YAML value (if any) is still honored. Tuning knobs below remain user-editable.
    Field("goal.enabled", "goal_enabled", "Enable goal mode", "bool", "Goal mode", ui_hidden=True),
    Field("goal.max_iterations", "goal_max_iterations", "Max continuations", "number", "Goal mode", minimum=1),
    Field(
        "goal.max_rounds_per_turn",
        "goal_max_rounds_per_turn",
        "Max rounds per goal turn",
        "number",
        "Goal mode",
        "Model rounds one goal-driven turn may run before it ends with a hand-back and the "
        "goal pauses (it stays active — send a message to continue). Bounds a runaway turn "
        "on a goal that can't be met. 0 = unlimited (Round hard cap still applies if set); "
        "with both set, the smaller wins.",
        minimum=0,
    ),
    Field(
        "goal.eval_model",
        "goal_eval_model",
        "Verifier model",
        "string_list",
        "Goal mode",
        "A single model or an ordered fallback chain (ADR 0133). Blank = routing.aux_model, then the main model.",
        options_source="slot_models",
    ),
    # ── Watches ──────────────────────────────────────────────────────────────
    # ADR 0067. Separate from Goal mode above: a goal is a bounded loop the agent DRIVES,
    # a watch is a condition an external process moves while the agent supervises. Both
    # keys were absent from FIELDS entirely, so neither was reachable from Settings —
    # `watches.enabled` could only be turned on by hand-editing YAML, on an install that
    # already ships the Watches panel in the Work hub.
    Field(
        "watches.enabled",
        "watches_enabled",
        "Enable watches",
        "bool",
        "Watches",
        "Let the agent create, list, update and clear watches to monitor several outside conditions at once. "
        "Turning this off does not delete saved watches. Watches created by you or a plugin are still "
        "checked.",
        info="Enables create_watch, list_watches, update_watch and clear_watch.",
    ),
    Field(
        "watches.interval",
        "watch_interval",
        "Poll cadence (seconds)",
        "number",
        "Watches",
        "How often the background check verifies active watches. Each watch's own interval sets its minimum "
        "time between checks. Values below 5 seconds are raised to 5 seconds.",
        info="Per-watch interval key: interval_s.",
        minimum=5,
    ),
    Field(
        "watches.keep_terminal_h",
        "watch_keep_terminal_h",
        "Keep finished watches (hours)",
        "number",
        "Watches",
        "How long a completed or expired watch stays listed before a background check deletes it. Set 0 to "
        "keep it forever. Earlier versions kept every watch forever, so lists could grow without limit during "
        "repeated monitoring.",
        minimum=0,
    ),
    # ── Room (`@name` group chat) ────────────────────────────────────────────
    # #3042's bounds, previously module constants in graph/mention_op.py plus an
    # implicit single round. Rendered so an operator can widen a truncating catch-up
    # window without hand-editing YAML — the workaround for a silent cap is to
    # re-mention, which fragments the very conversation the room exists to hold.
    Field(
        "room.catchup_max_messages",
        "room_catchup_max_messages",
        "Catch-up window (messages)",
        "number",
        "Room",
        "How many room messages an addressed participant is caught up on — 'the room since "
        "you last spoke'. Whichever of the two caps trips first wins; the window is taken "
        "from the newest end, and the operator is told when it truncated.",
        minimum=1,
        maximum=500,
    ),
    Field(
        "room.catchup_max_chars",
        "room_catchup_max_chars",
        "Catch-up window (characters)",
        "number",
        "Room",
        "Character ceiling on the same catch-up window. This is what keeps the cost of a "
        "room proportional to the conversation rather than to its length.",
        minimum=500,
        # Both caps carry a ceiling for the same reason `max_rounds` does: they are
        # per-dispatch COST knobs, and an unbounded one ships the whole thread as the
        # prompt on every addressed dispatch — the opposite of what this section is for.
        maximum=200000,
    ),
    Field(
        "room.max_rounds",
        "room_max_rounds",
        "Max rounds per address",
        "number",
        "Room",
        "How many serial round-robin rounds one `@` address may take. 3 (the default) lets "
        "the addressed set answer each other: it re-runs in the same order so each "
        "participant sees what the others just said. A round in which nobody speaks (a "
        "`pass`) settles the room early, and this cap is the backstop — so a cast with "
        "nothing more to say still costs one extra round to discover that. Set 1 for a "
        "single pass, where each addressee answers you once and never each other. A lone "
        "addressee runs one round however high this is.",
        minimum=1,
        maximum=10,
    ),
    # ── Chat (empty-chat presentation, #4570) ────────────────────────────────
    # The "Try one of these" starter chips a fresh chat shows. BOTH fields are ui_hidden
    # (#1076 one-editor-per-key): the dedicated Settings ▸ Chat ▸ "Starter prompts" editor
    # (bd-4wss) owns the toggle AND the list together, so neither renders in the generic
    # Behavior panel — editing them in two places would fork the state. They stay in FIELDS
    # so they round-trip through config_to_dict / the YAML writer / the /api/settings save.
    # The toggle still hot-reloads (restart False — runtime status recomputes the resolved
    # list each poll); the list is a list-of-dicts the string_list Field shape can't express.
    # "Chat" remains mapped in _SECTION_CATEGORY so the core-section→category guard stays
    # green even though the section now renders no generic group.
    Field(
        "chat.show_starter_prompts",
        "chat_show_starter_prompts",
        "Show starter prompts",
        "bool",
        "Chat",
        "The 'Try one of these' suggestions in an empty chat. Off hides them for this agent.",
        ui_hidden=True,
    ),
    Field(
        "chat.starter_prompts",
        "chat_starter_prompts",
        "Starter prompts",
        "object_list",
        "Chat",
        "Operator list of starter chips ({label, prompt, note?}) that replaces the built-in "
        "defaults; absent keeps the defaults, an empty list shows none. Validated defensively "
        "and capped; edited as structured config rather than in the generic Settings UI.",
        ui_hidden=True,
    ),
    # ── Persona (self-authored SOUL) ─────────────────────────────────────────
    # Guarded, default OFF. When on, the lead agent gets the `edit_soul` tool and can
    # rewrite sections of its own SOUL.md (persona only — ADR 0079; every edit snapshotted
    # + reversible via #1691). Crossing the operator-trust boundary (ADR 0066/0081) is an
    # opt-in: settable via YAML/API, but hidden from the generic Settings UI for now — the
    # dedicated Identity panel already owns SOUL, and this reload-live toggle can join it
    # later. ui_hidden keeps it in FIELDS so it round-trips.
    # Guarded agent-owned config writes. Same disposition as soul.self_edit_enabled below:
    # crossing into self-modification is the operator's explicit choice, so it ships off and
    # is settable via YAML/API while staying out of the generic Settings UI for now.
    # ui_hidden keeps it in FIELDS so it round-trips.
    Field(
        "tools.self_config_enabled",
        "tools_self_config_enabled",
        "Let the agent change its own operational config",
        "bool",
        "Tools",
        "When on, the lead agent gets a `set_config` tool over the same write path the CLI and "
        "console use. Fenced to OPERATIONAL keys (models, routing, plugin settings): it refuses "
        "filesystem, egress, plugins, operator, auth, soul and tools outright, so the agent can "
        "retune itself but never widen what it is allowed to do. Secrets are always refused.",
        ui_hidden=True,
    ),
    Field(
        "soul.self_edit_enabled",
        "soul_self_edit_enabled",
        "Let the agent edit its own persona (SOUL.md)",
        "bool",
        "Persona",
        "When on, the lead agent gets the `edit_soul` tool to rewrite sections of its own "
        "SOUL.md. Persona only, never operating doctrine (ADR 0079); each edit is snapshotted "
        "and reversible, and applies on the next turn.",
        ui_hidden=True,
    ),
    Field(
        "self_improvement.enabled",
        "self_improvement_enabled",
        "Enable self-improvement reviews",
        "bool",
        "Self-improvement",
        "After a goal or tracked task finishes, review the conversation for lasting improvements to "
        "Personality and skills. Requires the scheduler; runtime status warns if it is unavailable. Off by "
        "default. Automatic modes let the agent make lasting changes to itself. Proposal mode restricts the "
        "tools it can use.",
        info="Requires middleware.scheduler.",
    ),
    Field(
        "self_improvement.soul_md",
        "self_improvement_soul_md",
        "Personality changes",
        "select",
        "Self-improvement",
        "How a self-improvement review handles worthwhile changes to Personality.",
        info="Personality is stored in SOUL.md.",
        options=["off", "propose", "auto"],
    ),
    Field(
        "self_improvement.skills",
        "self_improvement_skills",
        "Skill changes",
        "select",
        "Self-improvement",
        "How a self-improvement review handles creating, updating and deleting skills. Automatic writes are "
        "blocked for shared stores without separate layers, because their change history would stay private "
        "to one agent and could not support shared rollback.",
        options=["off", "propose", "auto"],
    ),
    Field(
        "self_improvement.distillation",
        "self_improvement_distillation",
        "Post-goal review",
        "select",
        "Self-improvement",
        "After a goal finishes, choose whether reviews are off, only propose changes, or apply changes "
        "allowed by the settings above.",
        options=["off", "propose", "auto"],
    ),
    # ── Prompt caching ───────────────────────────────────────────────────────
    Field(
        "prompt_cache.enabled",
        "prompt_cache_enabled",
        "Enable prefix caching",
        "bool",
        "Caching",
        "Prefix caching on the stable prompt — attempted for EVERY model, gateway aliases "
        "included. A provider that rejects cache blocks falls back automatically; one that "
        "silently ignores them draws a warning in the logs so you know you're paying full "
        "input price.",
        scope="host",
    ),
    Field("prompt_cache.ttl", "prompt_cache_ttl", "Cache lifetime", "select", "Caching", options=["5m", "1h"], scope="host"),
    Field(
        "prompt_cache.warm.enabled",
        "cache_warming_enabled",
        "Cache warming",
        "bool",
        "Caching",
        "Reproduce the cached prefix on an interval (only for sporadic, latency-sensitive traffic).",
        scope="host",
    ),
    Field(
        "prompt_cache.warm.interval_seconds",
        "cache_warming_interval_seconds",
        "Warm interval (s)",
        "number",
        "Caching",
        minimum=1,
        scope="host",
    ),
    # ── Knowledge / memory ───────────────────────────────────────────────────
    Field("knowledge.top_k", "knowledge_top_k", "Knowledge results per reply", "number", "Knowledge", minimum=1),
    # Scope filter for the auto-inject RAG search (ADR 0069 D3a).
    Field(
        "knowledge.inject_namespaces",
        "knowledge_inject_namespaces",
        "Knowledge groups used in replies",
        "string_list",
        "Knowledge",
        "Limit knowledge automatically added to replies to these groups. Separate entries with commas or "
        "new lines. Enter two double quotation marks to include knowledge without a group; a blank line is "
        "ignored. Leave the list empty to allow all knowledge, as before. Searches the agent requests for "
        "memories or imported documents are not affected.",
        info='Groups are namespaces. Enter "" for an empty namespace. Search tools: memory_search and '
        "knowledge_search.",
    ),
    # Trust floor for the auto-inject RAG hits (ADR 0069 D8).
    Field(
        "knowledge.inject_min_trust",
        "knowledge_inject_min_trust",
        "Minimum trust for knowledge in replies",
        "number",
        "Knowledge",
        "Minimum trust level for knowledge automatically added to a reply. Choose 1 to include everything, "
        "ranking lower-trust results below higher-trust results. Choose 2 to exclude imported or outside "
        "content, including web pages, YouTube, PDFs and media. Choose 3 to include only knowledge you "
        "wrote. The agent can still search excluded memories and documents when needed, with their trust "
        "level shown.",
        info="On-demand memory_search and knowledge_search are not filtered by this setting.",
        minimum=1,
        maximum=3,
    ),
    # Projected-context budget (ADR 0108 D6).
    Field(
        "context.budget_pct",
        "context_budget_pct",
        "Injected-context budget (% of model window)",
        "number",
        "Knowledge",
        "How much of the model's context window the per-turn injected context (working "
        "state, always-on memory, the skill index, the prior-session digest, recalled "
        "knowledge) may use. When it overflows, the lowest-priority parts shed first — "
        "recalled knowledge, then the prior-session digest, then skill descriptions; "
        "working state and always-on memory are never shed. Never below 16k chars (≈4k "
        "tokens — room for always-on memory and the prior-session digest), so on a 32k "
        "window or smaller the floor applies. The default (8% ≈ 10k tokens on a 128k "
        "window) is larger than a typical turn injects, so nothing is shed until you lower "
        "it. 0 = no budget. No budget either when the gateway reports no window for the "
        "model.",
        minimum=0,
        maximum=100,
    ),
    # Prior-session digest policy (ADR 0108 D9).
    Field(
        "context.prior_sessions",
        "context_prior_sessions",
        "Prior-session digest",
        "select",
        "Knowledge",
        'Choose which past conversations to summarize for each turn. "newest", the default, adds one '
        'attributed line for each recent conversation, as before. "relevant" includes only conversations '
        'matching the current question, best matches first. It uses "newest" if the question is empty or '
        'the search index is unavailable. "off" adds no automatic digest, but the agent can still search '
        "and read past conversations when needed. The current conversation's summary is never included as a"
        " past conversation.",
        info="Relevant matching uses full-text session search. On-demand tools: session_search and recall_session.",
        options=["newest", "relevant", "off"],
    ),
    # Prior-session digest ceilings (ADR 0021; wired in #3308).
    Field(
        "memory.max_sessions",
        "memory_max_sessions",
        "Prior-session digest size",
        "number",
        "Knowledge",
        "How many past sessions the prior-session digest may list each turn. One "
        "attributed line each (id, time, surface, topic, message count) — roughly 30 "
        "tokens per entry. Lower it to keep continuity while spending less of the turn "
        "on unrelated history; it is a ceiling, not a switch, so to remove the digest "
        'entirely set the prior-session digest policy to "off".',
        minimum=1,
        maximum=100,
    ),
    Field(
        "memory.max_tokens",
        "memory_max_tokens",
        "Prior-session digest token cap",
        "number",
        "Knowledge",
        "Token ceiling for the rendered digest block (estimated at 4 characters per "
        "token). Entries past the ceiling drop from the end — oldest first under "
        '"newest", lowest-ranked first under "relevant". With the default digest '
        "size the block lands well under this cap, so the session count is usually the "
        "binding limit.",
        minimum=1,
        maximum=100000,
    ),
    # Shared operator profile (ADR 0125 P2-G1, D7). Its own "Memory" section so the
    # privacy decision — does this agent see the operator's standing profile? — reads
    # on its own, not buried among the recall-tuning knobs above.
    Field(
        "memory.shared_profile",
        "memory_shared_profile",
        "Share operator profile",
        "bool",
        "Memory",
        "Share the operator profile (name, timezone, standing preferences) with this "
        "agent. Off for sandboxed or client-facing agents.",
    ),
    Field(
        "memory.whole_store_read",
        "memory_whole_store_read",
        "Whole-store memory selection",
        "bool",
        "Memory",
        "On weak similarity matches, let a small model select relevant memories from a small store. "
        "Off by default. Stays off while the select model resolves to the main model.",
    ),
    Field(
        "memory.whole_store_max_rows",
        "memory_whole_store_max_rows",
        "Whole-store row limit",
        "number",
        "Memory",
        "Maximum live memories for whole-store selection.",
        minimum=1,
    ),
    Field(
        "memory.whole_store_weak_score",
        "memory_whole_store_weak_score",
        "Weak similarity threshold",
        "number",
        "Memory",
        "Select memories from the whole store only when the best result from the usual search scores below "
        "this value.",
        info="The score is top-k cosine similarity.",
        minimum=-1,
        maximum=1,
    ),
    Field(
        "memory.select_model",
        "memory_select_model",
        "Memory selection model",
        "string_list",
        "Memory",
        "Model for memory selection — a single model or an ordered fallback chain (ADR 0133). "
        "Falls back to routing.aux_model, then the main model. "
        "Whole-store selection stays off when this resolves to the main model.",
        options_source="slot_models",
    ),
    # Session-memory LLM passes (ADR 0133 D5/D6) — each a single model or an ordered fallback
    # chain. ui_hidden for now: they round-trip through config_to_dict / the YAML writer so the
    # config shape is live, but the dedicated editor lands with the rest of the role-chain UI
    # (M7). Inheritance (role_chain): harvest → aux, facts → harvest, gist → aux.
    Field(
        "memory.harvest_model",
        "memory_harvest_model",
        "Memory harvest model",
        "string_list",
        "Memory",
        "Model for the session-end conversation-harvest pass — a single model or an ordered "
        "fallback chain (ADR 0133). Blank = routing.aux_model, then the main model.",
        options_source="slot_models",
        ui_hidden=True,
    ),
    Field(
        "memory.facts_model",
        "memory_facts_model",
        "Memory facts model",
        "string_list",
        "Memory",
        "Model for the session-end fact-extraction pass — a single model or an ordered fallback "
        "chain (ADR 0133). Blank = memory.harvest_model, then routing.aux_model, then the main model.",
        options_source="slot_models",
        ui_hidden=True,
    ),
    Field(
        "memory.gist_model",
        "memory_gist_model",
        "Memory gist model",
        "string_list",
        "Memory",
        "Model for the short session-gist summary — a single model or an ordered fallback chain "
        "(ADR 0133). Blank = routing.aux_model, then the main model.",
        options_source="slot_models",
        ui_hidden=True,
    ),
    Field("memory.session_gist", "memory_session_gist", "Conversation summaries", "bool", "Memory",
          "Generate a short gist after a chat goes quiet and has four new messages."),
    Field("memory.gist_idle_seconds", "memory_gist_idle_seconds", "Quiet time before a summary (seconds)", "number", "Memory",
          "Quiet time before generating a session gist.", minimum=1),
    Field("memory.closed_session_days", "memory_closed_session_days", "Closed-chat digest days", "number", "Memory",
          "Keep a chat closed with “Save a summary” in the prior-sessions digest, marked closed, "
          "for this many days. 0 turns the carry-over off.", minimum=0),
    # Hot-memory write confirm gate (ADR 0069 D8).
    Field(
        "knowledge.hot_write_confirm",
        "knowledge_hot_write_confirm",
        "Require approval for always-on memory",
        "bool",
        "Knowledge",
        "Prevent the agent from saving always-on memory and tell it to ask you instead. Only you can add "
        "facts used in every turn, through the knowledge browser or memory inspector. Every always-on write"
        " records an event whether this setting is on or off.",
        info='Blocks memory_save with delivery "always" and knowledge_ingest with domain "hot". Each write emits'
        " memory.hot_written.",
    ),
    # Tier (ADR 0041 / bd-2wu) — mirrors `skills.scope`; the commons lives at `commons.path`.
    Field(
        "knowledge.scope",
        "knowledge_scope",
        "Knowledge sharing",
        "select",
        "Knowledge",
        'Choose how this agent uses knowledge. "scoped" uses private knowledge only. "shared" uses the '
        'shared knowledge store on this computer. "layered" reads shared and private knowledge, saves '
        "privately, and shares proven facts. Leave blank for private knowledge only. Agents using shared or"
        " layered knowledge must use the same embedding model.",
        options=["scoped", "shared", "layered"],
        restart=True,
    ),
    Field(
        "knowledge.embeddings",
        "knowledge_embeddings",
        "Semantic recall (embeddings)",
        "bool",
        "Knowledge",
        "Search by meaning as well as keywords, then combine the results. Requires the gateway to provide "
        "the embedding model. Off, or if that model is unavailable, search uses keywords only.",
        info="Combines FTS5 and vector search with reciprocal rank fusion (RRF).",
        restart=True,
    ),
    Field(
        "knowledge.embed_model",
        "embed_model",
        "Embedding model",
        "select",
        "Knowledge",
        "Gateway model used to embed for semantic recall (NOT the chat model). Picked from "
        "the models your gateway serves — a wrong alias silently degrades recall to "
        "keyword-only. Falls back to a free-text field if the gateway can't be listed.",
        options_source="models",
    ),
    Field(
        "knowledge.transcribe_model",
        "transcribe_model",
        "Transcription model",
        "string",
        "Knowledge",
        "Gateway speech-to-text model for importing audio and video, such as whisper-1. Leave blank to turn"
        " off audio and video import. Importing video requires ffmpeg on this computer to extract its "
        "audio.",
        info="Uses the OpenAI-compatible /audio/transcriptions endpoint.",
        options_source="models",
        restart=True,
    ),
    Field(
        "knowledge.image_describe_model",
        "image_describe_model",
        "Image description model",
        "string_list",
        "Knowledge",
        "Vision-capable gateway model used to DESCRIBE attached images when the chat model "
        "can't see them (text-only) — a single model or an ordered fallback chain (ADR 0133). "
        "The screenshot is sent to this model; its description + any transcribed text is inlined "
        "as context. Blank inherits the main model chain; image description is unavailable "
        "when the resolved models cannot read images. "
        "Needs a vision model (e.g. protolabs/smart); the chat model can stay text-only.",
        options_source="slot_models",
        restart=True,
    ),
    Field(
        "knowledge.recall_preview_chars",
        "knowledge_recall_preview_chars",
        "Recall preview length",
        "number",
        "Knowledge",
        "How many characters of each recalled chunk the model sees. Bigger carries more "
        "answer-bearing context at no retrieval cost.",
        minimum=1,
        restart=True,
    ),
    Field(
        "knowledge.vector_k",
        "knowledge_vector_k",
        "Search candidates to combine",
        "number",
        "Knowledge",
        "How many keyword and meaning-based search candidates to combine before selecting the final "
        "results. A larger pool can find more relevant knowledge but is slightly slower.",
        info="FTS5 and vector candidates are combined with reciprocal rank fusion (RRF), before the top-k cut.",
        minimum=1,
        restart=True,
    ),
    Field(
        "knowledge.rrf_k",
        "knowledge_rrf_k",
        "Search rank balance",
        "number",
        "Knowledge",
        "Control how much a result's rank affects its combined search score. Higher values reduce the "
        "difference between ranks. The standard default is 60.",
        info="Reciprocal rank fusion constant, k.",
        minimum=1,
        restart=True,
    ),
    Field(
        "knowledge.min_score",
        "knowledge_min_score",
        "Recall relevance floor",
        "number",
        "Knowledge",
        "Exclude combined search results below this score, so weak matches are not added to unrelated "
        "replies. Set 0 to keep all results. Scores do not use a fixed scale, so adjust this by checking "
        "the results.",
        info="RRF scores are not normalized.",
        minimum=0,
        restart=True,
    ),
    Field(
        "knowledge.chunk_max_chars",
        "knowledge_chunk_max_chars",
        "Ingest chunk size",
        "number",
        "Knowledge",
        "Large ingests (conversation summaries, pasted docs) are split into pieces at most "
        "this many characters before embedding, so each passage gets its own vector. Smaller = "
        "more precise recall, more rows. Content under this size isn't split.",
        minimum=1,
        restart=True,
    ),
    Field(
        "knowledge.chunk_overlap_chars",
        "knowledge_chunk_overlap_chars",
        "Ingest chunk overlap",
        "number",
        "Knowledge",
        "Characters shared between adjacent chunks so a span straddling a split is still wholly "
        "present in one chunk. 0 = no overlap.",
        minimum=0,
        restart=True,
    ),
    Field(
        "knowledge.contextual_enrichment",
        "knowledge_contextual_enrichment",
        "Contextual enrichment",
        "bool",
        "Knowledge",
        "Before indexing a split document, ask the fast model to add one line explaining how each piece "
        "fits the whole document. This improves meaning-based and keyword search. It costs one fast-model "
        "call per piece during import, not during searches. Off by default.",
        info="Uses Anthropic's Contextual Retrieval approach.",
        restart=True,
    ),
    Field(
        "knowledge.attach_inline_budget",
        "knowledge_attach_inline_budget",
        "Chat attachment inline budget",
        "number",
        "Knowledge",
        "A file dropped in chat is inlined whole if its text is at or under this many "
        "characters; a larger doc is indexed for retrieval instead, with only a lede of this "
        "length inlined — so a big document never gets dumped into the turn.",
        minimum=1,
    ),
    # The Skills surface owns the enable action; the index is initialized at boot.
    Field(
        "skills.enabled",
        "skills_enabled",
        "Skills",
        "bool",
        "Skills",
        "Let the agent follow saved step-by-step guides.",
        restart=True,
        ui_hidden=True,
    ),
    # minimum=0 (not 1): 0 = "index off, but /slash + load_skill still work" — a
    # coherent middle ground vs skills.enabled:false (which kills everything). The
    # runtime (KnowledgeMiddleware + runtime/context.py) honors 0, so the schema must
    # let it through validation (ADR 0060).
    Field(
        "skills.top_k",
        "skills_top_k",
        "Skills shown with full summaries (all are always listed)",
        "number",
        "Knowledge",
        minimum=0,
    ),
    Field(
        "checkpoint.db_path",
        "checkpoint_db_path",
        "Conversation history database",
        "path",
        "Knowledge",
        "SQLite path for per-session chat history (survives restarts). Blank = in-memory.",
        restart=True,
        path_kind="file",
    ),
    Field(
        "checkpoint.keep_per_thread",
        "checkpoint_keep_per_thread",
        "History: keep N per session",
        "number",
        "Knowledge",
        "Latest checkpoints retained per chat session.",
        minimum=1,
    ),
    Field(
        "checkpoint.max_age_days",
        "checkpoint_max_age_days",
        "History: max age (days)",
        "number",
        "Knowledge",
        "Drop whole sessions idle longer than this (0 = never).",
        minimum=0,
    ),
    Field(
        "checkpoint.prune_interval_hours",
        "checkpoint_prune_interval_hours",
        "History: prune every (hours)",
        "number",
        "Knowledge",
        "How often the prune sweep runs (0 disables it).",
        minimum=0,
        restart=True,
    ),
    Field(
        "checkpoint.harvest_enabled",
        "checkpoint_harvest_enabled",
        "History: harvest to knowledge",
        "bool",
        "Knowledge",
        "Summarize a session into the searchable knowledge base before pruning/deleting it.",
    ),
    Field(
        "checkpoint.vacuum",
        "checkpoint_vacuum",
        "History: reclaim disk after prune",
        "bool",
        "Knowledge",
        "Reclaim disk space after deleting old history by shrinking the write log and database. Older "
        "databases reuse freed space but cannot shrink while the server runs, because that would block "
        "writes. A one-time migration with the server stopped enables shrinking. The next startup can do "
        "this using the setting below, or you can run the history migration command.",
        info="Truncates the WAL and uses incremental vacuum. Legacy databases have auto_vacuum=NONE. Migration "
        "runs PRAGMA auto_vacuum=INCREMENTAL; VACUUM;. Manual command: protoagent checkpoint migrate.",
    ),
    Field(
        "checkpoint.vacuum_legacy_on_start",
        "checkpoint_vacuum_legacy_on_start",
        "History: migrate older database at startup",
        "bool",
        "Knowledge",
        "At startup, before opening history, migrate an older database so it can return freed space to "
        "disk. This happens once, only when at least half the file or 256 MB is free space and the disk has"
        " enough room. That startup takes a few extra seconds. Off: the database keeps reusing freed space "
        "but does not shrink.",
        info="Converts auto_vacuum=NONE using PRAGMA auto_vacuum=INCREMENTAL; VACUUM;.",
        restart=True,
    ),
    Field(
        "checkpoint.prune_on_write",
        "checkpoint_prune_on_write",
        "History: prune on every write",
        "bool",
        "Knowledge",
        "Apply the per-conversation history limit after every save, not only during scheduled cleanup. This"
        " keeps one long turn from growing history without limit. Keep the latest saved states needed to "
        "resume, including those needed by a running helper agent. Off: only scheduled cleanup trims "
        "history.",
    ),
    Field(
        "checkpoint.offload_media",
        "checkpoint_offload_media",
        "History: store images once per session",
        "bool",
        "Knowledge",
        "Store large images in messages (screenshots, renders, pasted pictures) once per session instead of "
        "inside every checkpoint. The agent and the console still see the same images. Off = every "
        "checkpoint carries a full copy of each image.",
    ),
    Field(
        "checkpoint.alert_db_mb",
        "checkpoint_alert_db_mb",
        "History: alert when database exceeds (MB)",
        "number",
        "Knowledge",
        "Show a warning banner when the history database and its write log exceed this size. The managing "
        "agent also checks each local agent's history. Set 0 for no alert.",
        info="Size includes checkpoints.db and its WAL.",
        minimum=0,
    ),
    Field(
        "checkpoint.alert_thread_mb",
        "checkpoint_alert_thread_mb",
        "History: alert when one session exceeds (MB)",
        "number",
        "Knowledge",
        "Show a warning banner naming any single session whose stored history passes this size. 0 = no alert.",
        minimum=0,
    ),
    Field(
        "knowledge.facts",
        "knowledge_facts",
        "Extract semantic facts",
        "bool",
        "Knowledge",
        "When a conversation is retired, also use the fast model to extract lasting facts and combine them "
        "with stored knowledge. This runs as part of the conversation summary process.",
    ),
    # ── Skills (ADR 0041 tiered stores) ──────────────────────────────────────
    # `skills.scope` is the agent's own choice of how it participates in the
    # fleet's skill library; `commons.path` is the box-shared location of that
    # library (host-scoped — every agent on the box reads the same commons).
    Field(
        "skills.scope",
        "skills_scope",
        "Skill sharing",
        "select",
        "Skills",
        "How this agent uses skills: scoped (private only), shared (shared skills only), "
        "or layered (read both, save privately, and share when ready). Leave blank to use the agent’s default.",
        options=["scoped", "shared", "layered"],
    ),
    Field(
        "skills.self_edit_enabled",
        "skills_self_edit_enabled",
        "Let the agent edit its own skills",
        "bool",
        "Skills",
        "When on, the agent gets `update_skill` and `delete_skill`, so it can change its own skills "
        "when you ask or when it learns a fix. Each change saves the old version for rollback. Skills "
        "that ship with a plugin or live in the shared library stay read-only.",
    ),
    Field(
        "commons.path",
        "commons_path",
        "Shared skills location",
        "path",
        "Skills",
        "Shared skill library read by every agent on this computer. Leave blank to use the default location.",
        scope="host",
    ),
    # MCP server sharing tier (ADR 0041) — mirrors skills.scope. The commons of shared
    # servers lives at `commons.path`/mcp-servers.json; share/unshare moves a server
    # between this agent's config and that commons (Settings ▸ MCP).
    Field(
        "mcp.scope",
        "mcp_scope",
        "Connector sharing",
        "select",
        "MCP",
        "Choose which connectors this agent uses: only those added to this agent, or those plus connectors "
        "shared with every agent on this computer. Leave unset to use only this agent's connectors. A shared "
        "connector runs on every agent with its saved secrets. Share only connectors you trust.",
        options=["scoped", "layered"],
        option_labels={
            "scoped": "Only this agent's servers",
            "layered": "This agent's servers and shared ones",
        },
    ),
    # ── Filesystem (ADR 0007 operator primitives) — the fenced project fs toolset,
    # incl. the dual-use ``run_command``. Per-agent (leaf scope): an operator can
    # fully remove run_command for one agent while siblings keep it. Hot-reloads:
    # a save rebuilds the graph, so binding changes apply without a restart. ──────
    Field(
        "filesystem.enabled",
        "filesystem_enabled",
        "Filesystem tools",
        "bool",
        "Filesystem",
        "Let the agent list, read, search, write and edit files, and run commands within its allowed projects. "
        "Off: none of these tools are available. If no projects are configured, a default project with read and "
        "write access is provided.",
        info="The command tool is run_command. The default project is named workspace.",
    ),
    Field(
        "filesystem.allow_run",
        "filesystem_allow_run",
        "Allow shell commands",
        "bool",
        "Filesystem",
        "Let the agent run arbitrary shell commands in a project folder, using the server user's permissions. "
        "Off: the command tool is not created, so the model cannot see or call it. File reading and writing "
        "tools remain available. This fully turns off shell access.",
        info="Controls run_command.",
        depends_on={"key": "filesystem.enabled"},
        credential_plane=True,
    ),
    Field(
        "filesystem.run_requires_approval",
        "filesystem_run_requires_approval",
        "Require approval per command",
        "bool",
        "Filesystem",
        "Ask for your approval before running each shell command or Python script. Scripts run as the server "
        "user and can do anything a shell command can, so turning this off removes the check for both. Turn "
        "this off only in a hardened container or a trusted autonomous deployment.",
        info="Applies to run_command and execute_code. Without it, execute_code can get around shell approval. "
        "Approval is human-in-the-loop (HITL).",
        depends_on={"key": "filesystem.allow_run"},
    ),
    Field(
        "filesystem.write_requires_approval",
        "filesystem_write_requires_approval",
        "Ask before changing existing files",
        "bool",
        "Filesystem",
        "Ask for your approval before the agent replaces or edits an existing file. "
        "The agent never asks for approval when creating a new file.",
        depends_on={"key": "filesystem.enabled"},
    ),
    Field(
        "filesystem.delete_requires_approval",
        "filesystem_delete_requires_approval",
        "Ask before deleting files",
        "bool",
        "Filesystem",
        "Ask for your approval before the agent deletes a file. Off: it deletes files on its own in every "
        "folder where it is allowed to delete.",
        info="Applies to delete_file. The /bypass toggle never skips it.",
        depends_on={"key": "filesystem.enabled"},
    ),
    Field(
        "filesystem.bypass_allowed",
        "filesystem_bypass_allowed",
        "Allow /bypass",
        "bool",
        "Filesystem",
        "Permit the per-tab /bypass chat toggle to skip the approval gate. Off = "
        "approvals are enforced regardless of any caller-supplied bypass flag.",
        depends_on={"key": "filesystem.run_requires_approval"},
    ),
    Field(
        "filesystem.run_auto_approve",
        "filesystem_run_auto_approve",
        "Commands that skip approval",
        "string_list",
        "Filesystem",
        "Command beginnings, one per line, such as git status, git diff or npx vitest run, that run without "
        "asking. Matching is word by word from the start, so git diff also covers git diff --stat, but not git "
        "difftool. Commands with special shell characters always ask. List commands that mostly read. A test "
        "runner runs project code the agent can edit. Entries that are too broad, such as npx, sh or git alone, "
        "are ignored.",
        info="Shell metacharacters that always ask: ; & | $ ` ( ) < > * ? ~ and similar.",
        depends_on={"key": "filesystem.run_requires_approval"},
    ),
    # Unattended approval policy (ADR 0124 D5) — allow / ask / never for a turn nobody is
    # watching. Three string lists, so the section rides the ordinary string_list editor.
    Field(
        "unattended.allow",
        "unattended_allow",
        "Run without asking",
        "string_list",
        "Unattended approvals",
        "Actions an unattended turn (scheduled, watch, inbox, webhook, background or "
        "goal-driven) may approve for itself. One per line: a tool name (`run_command`) or one "
        "action of a tool (`fleet_member_restart:start`). Anything listed in none of the three "
        "lists is refused. A hub always starts with one allowance: starting a local fleet "
        "member whose process is dead (`fleet_member_restart:start`). List that tool in any "
        "of the three lists to replace it.",
    ),
    Field(
        "unattended.ask",
        "unattended_ask",
        "Ask first",
        "string_list",
        "Unattended approvals",
        "Actions that park ONE decision showing the tool and its arguments, and run only "
        "after you approve it. Same entry format. An entry here wins over the same entry "
        "under Run without asking.",
    ),
    Field(
        "unattended.never",
        "unattended_never",
        "Never run unattended",
        "string_list",
        "Unattended approvals",
        "Tools an unattended turn is refused outright, before they run. Same entry format. "
        "An entry here wins over the other two lists. Operator chat turns are not affected "
        "by any of these lists.",
    ),
    Field(
        "filesystem.run_command_env_passthrough",
        "filesystem_run_command_env_passthrough",
        "Environment variables for commands",
        "string_list",
        "Filesystem",
        "Shell commands run project code, such as tests, builds and scripts, without this agent's identity and "
        "without values that look like credentials. This stops a test suite from acting as this agent or "
        "writing into its data. List exact variable names, one per line, to keep anyway. For example, a GitHub "
        "token for a project that uses the GitHub command-line tool.",
        info="Applies to run_command. Removed: A2A_AUTH_TOKEN, AGENT_NAME, PROTOAGENT_*, *_API_KEY, *_TOKEN, "
        "*_SECRET and similar. Example entry: GH_TOKEN for gh.",
        depends_on={"key": "filesystem.allow_run"},
    ),
    Field(
        "filesystem.compact_command_output",
        "filesystem_compact_command_output",
        "Compact command output",
        "bool",
        "Filesystem",
        "Shorten long output from successful shell commands. Remove formatting codes, collapse repeated lines, "
        "and keep the beginning and end. Failed commands are never shortened. Full output is saved to a "
        "separate file whose name appears in the result.",
        info="Applies to run_command output; removes ANSI codes.",
        depends_on={"key": "filesystem.allow_run"},
    ),
    Field(
        "filesystem.compact_command_output_threshold",
        "filesystem_compact_command_output_threshold",
        "Command output threshold (characters)",
        "number",
        "Filesystem",
        "Output at or below this length is returned unchanged. Must be a positive integer; "
        "invalid values fall back to 8000 characters.",
        minimum=1,
        depends_on={"key": "filesystem.compact_command_output"},
    ),
    Field(
        "filesystem.editor_command",
        "filesystem_editor_command",
        "Open-in-editor command",
        "string",
        "Filesystem",
        "Your desktop editor's command, such as `zed`, `code -g` or `cursor -g`. When set, the agent can open a "
        "file at a chosen line in that editor on this computer. Access stays limited to managed projects, like "
        "other file tools. Leave empty to make this unavailable. Useful only when the agent runs on your own "
        "desktop.",
        info="Enables open_in_editor.",
        depends_on={"key": "filesystem.enabled"},
        credential_plane=True,
    ),
    Field(
        "filesystem.shell_first",
        "filesystem_shell_first",
        "Shell-first file browsing",
        "bool",
        "Filesystem",
        "Let the main agent browse folders and search files with shell commands instead of separate browsing "
        "tools. Remove those tools and their descriptions from its prompt. Applies only when shell commands run "
        "without approval and the computer is not running Windows; otherwise each read would need approval. "
        "File reading, editing and writing tools remain. Helper agents keep all read tools.",
        info="Hides list_dir, find_files and search_files; uses ls, find and rg through run_command. Keeps "
        "read_file, edit_file and write_file.",
        depends_on={"key": "filesystem.run_requires_approval", "equals": False},
    ),
    Field(
        "filesystem.code_pane",
        "filesystem_code_pane",
        "Code pane",
        "bool",
        "Filesystem",
        "Explore files and review diffs beside chat. Edit and save in writable projects. When on, the agent can show a file at a chosen "
        "line with a note. File paths in tool output open in the Code pane, and Settings → Chat → Open files in "
        "offers protoAgent. Off, the default: the tool and pane are unavailable, and file links open in your "
        "external editor.",
        info="Enables show_code. Design reference: ADR 0112.",
        depends_on={"key": "filesystem.enabled"},
    ),
    Field(
        "filesystem.editor_handoff",
        "filesystem_editor_handoff",
        "Continue chat in the editor",
        "bool",
        "Filesystem",
        "When the agent opens a file in your editor, also hand over this chat. A new agent conversation started "
        "in Zed for that project within 2 minutes continues this conversation instead of starting fresh. Off: "
        "only open the file.",
        info="Trigger: open_in_editor. Zed integration: protoagent-acp.",
        depends_on={"key": "filesystem.editor_command"},
    ),
    # ── Tools — the operator denylist over the assembled toolset ────────────────
    Field(
        "tools.disabled",
        "tools_disabled",
        "Turned-off tools",
        "string_list",
        "Tools",
        "Tools this agent cannot use, one per line. This covers built-in tools, plugin tools, Connector tools, "
        "file tools and tools for helper agents and outside agents. Changes apply when you save.",
        info="Enter exact tool names, such as run_command. The agent graph rebuilds on save.",
    ),
    Field(
        "tools.subagent_only",
        "tools_subagent_only",
        "Tools only helper agents can use",
        "string_list",
        "Tools",
        "Tools the main agent cannot use directly, one per line. A helper agent can still use them if its "
        "allowed list includes them. The main agent reaches them only by giving work to that helper agent. "
        "Changes apply when you save.",
        info="Enter exact tool names. The lead delegates with `task`.",
    ),
    Field(
        "tools.fleet_diagnostics.enabled",
        "tools_fleet_diagnostics_enabled",
        "Let the model inspect your agents",
        "bool",
        "Tools",
        "Let the model use limited, read-only diagnostics about your agents. Off by default. Diagnostics still "
        "require operator authentication.",
        info="Enables fleet_diagnostics.",
    ),
    Field(
        "tools.fleet_demo.enabled",
        "tools_fleet_demo_enabled",
        "Expose demo-agent tools to the model",
        "bool",
        "Tools",
        "Let the managing agent create temporary demo agents. These tools can act only on demo agents they "
        "created, never on regular agents. Off by default.",
        info="Enables fleet_demo_* tools. Created agents are stamped `demo: true`.",
    ),
    Field(
        "tools.fleet_demo.max_live",
        "tools_fleet_demo_max_live",
        "Demo agents: live cap",
        "number",
        "Tools",
        "Maximum demo agents running at once. Another cannot be created until one is deleted or expires.",
        minimum=1,
    ),
    Field(
        "tools.fleet_demo.ttl_hours",
        "tools_fleet_demo_ttl_hours",
        "Demo agents: lifetime (hours)",
        "number",
        "Tools",
        "How many hours a demo agent can exist before deletion. Expired demo agents are deleted before each new "
        "one is created.",
        minimum=1,
    ),
    Field(
        "model_passthrough.allow_remote",
        "model_passthrough_allow_remote",
        "Allow remote callers",
        "bool",
        "Model passthrough",
        "Let callers outside this computer use the direct model connection. They still need an access token.",
    ),
    # ── Middleware toggles ───────────────────────────────────────────────────
    Field("middleware.knowledge", "knowledge_middleware", "Use knowledge in replies", "bool", "Middleware"),
    Field("middleware.memory", "memory_middleware", "Use memory in replies", "bool", "Middleware"),
    Field("middleware.audit", "audit_middleware", "Record an activity log", "bool", "Middleware"),
    Field("quiet_hours.enabled", "quiet_hours_enabled", "Enable quiet hours", "bool", "Quiet hours",
          description="Hold routine notifications for one digest. Urgent notifications and questions still arrive "
                      "immediately."),
    Field("quiet_hours.start", "quiet_hours_start", "Start (HH:MM)", "string", "Quiet hours"),
    Field("quiet_hours.end", "quiet_hours_end", "End (HH:MM)", "string", "Quiet hours"),
    Field("quiet_hours.timezone", "quiet_hours_timezone", "Timezone", "string", "Quiet hours",
          description="IANA timezone, for example America/Los_Angeles. Leave empty to use this computer's local time.",
          placeholder="This computer's timezone"),
    Field("push.all_notices", "push_all_notices", "Push every notification", "bool", "Notifications",
          description="Off: only questions and urgent notifications reach your devices. On: every notification does."),
    Field("decisions.never_block", "decisions_never_block", "Ask decisions without pausing", "bool", "Decisions",
          description="No longer has an effect: a decision the agent asks is always saved and the turn ends, "
                      "so the chat stays free for any message."),
    Field("web.search_provider", "web_search_provider", "Search provider", "select", "Web",
          options=["duckduckgo", "tavily", "firecrawl", "searxng"],
          description="Where the agent sends web searches. Tavily and Firecrawl use API keys from environment variables. If "
                      "the chosen provider fails, DuckDuckGo answers instead.",
          info="Tool: web_search. Environment variables: TAVILY_API_KEY and FIRECRAWL_API_KEY."),
    Field("web.searxng_url", "web_searxng_url", "SearXNG URL", "string", "Web",
          description="Base URL of the SearXNG service you run.",
          info="For basic auth, set both SEARXNG_BASIC_AUTH_USER and SEARXNG_BASIC_AUTH_PASS as environment "
               "variables. Never put the login in the config file."),
    Field("web.extract_provider", "web_extract_provider", "Extract provider", "select", "Web",
          options=["none", "firecrawl", "tavily"],
          description="Where fetch_url sends pages to read their rendered text. If the chosen provider fails, the plain "
                      "fetch answers instead. Keys come from the FIRECRAWL_API_KEY or TAVILY_API_KEY environment "
                      "variable."),
    Field("spend_cap.enabled", "spend_cap_enabled", "Cap unattended spend", "bool", "Spend cap",
          description="Pause all unattended turns at either daily hard limit until an operator answers the decision."),
    Field("spend_cap.daily_cost_hard_limit", "spend_cap_daily_cost_hard_limit", "Daily cost hard limit (USD)",
          "number", "Spend cap", minimum=0,
          description="Autonomous turn cost per UTC day. Zero pauses immediately. Answering permits the rest of the day."),
    Field("spend_cap.daily_token_hard_limit", "spend_cap_daily_token_hard_limit", "Daily token hard limit",
          "number", "Spend cap", minimum=0,
          description="Autonomous tokens per UTC day, including subscription turns. Zero pauses immediately."),
    Field("spend_cap.daily_cost_soft_limit", "spend_cap_daily_cost_soft_limit", "Daily cost soft limit (USD)",
          "number", "Spend cap", minimum=0,
          description="Send one notification a day when unattended cost passes this amount, before the hard limit pauses "
                      "work. Set 0 for no notification."),
    Field("spend_cap.daily_token_soft_limit", "spend_cap_daily_token_soft_limit", "Daily token soft limit",
          "number", "Spend cap", minimum=0,
          description="Send one notification a day when unattended token use passes this count, before the hard limit "
                      "pauses work. Set 0 for no notification."),
    Field("middleware.scheduler", "scheduler_enabled", "Scheduler", "bool", "Middleware"),
    # Enforcement is a code/YAML fork seam (deny-list + rate-limits + a pluggable
    # predicate), not a console feature: the bare on/off toggle is a no-op until a
    # policy is configured in YAML, so it's ui_hidden (kept in FIELDS for config
    # round-trip). See docs/reference/configuration.md `## enforcement`.
    Field("middleware.enforcement", "enforcement_enabled", "Tool enforcement", "bool", "Middleware", ui_hidden=True),
    # ── Telemetry (local cost/latency store, ADR 0006) ───────────────────────
    Field(
        "telemetry.fleet_trace_export",
        "fleet_trace_export_enabled",
        "Fleet trace export",
        "bool",
        "Telemetry",
        "Write one per-turn trajectory row (OpenAI chat format) to <instance>/fleet-traces/ "
        "for the agent-fleet flywheel. Off by default; dumps stay on this machine until you "
        "ship them (scripts/setup_fleet_tracing.sh). Env PROTOAGENT_FLEET_TRACE_EXPORT overrides.",
        restart=True,
    ),
    Field(
        "telemetry.enabled",
        "telemetry_enabled",
        "Store telemetry locally",
        "bool",
        "Telemetry",
        "Persist a per-turn cost/latency row to a local SQLite DB (queryable in Settings → "
        "Telemetry). Off = nothing is recorded — no store is opened. Stays on your machine; "
        "it is never sent anywhere.",
        restart=True,
        scope="host",
    ),
    Field(
        "telemetry.retention_days",
        "telemetry_retention_days",
        "Telemetry retention (days)",
        "number",
        "Telemetry",
        "Auto-prune rows older than this (0 = keep forever).",
        minimum=0,
        restart=True,
        scope="host",
    ),
    Field(
        "telemetry.ledger_retention_days",
        "ledger_retention_days",
        "Delegation history retention (days)",
        "number",
        "Telemetry",
        "Auto-prune delegation-ledger rows (who handed what work to whom, and each run's "
        "tree) older than this. 0 = keep forever, the default; the org chart's lifetime "
        "stats read the whole history.",
        minimum=0,
        restart=True,
        scope="host",
    ),
    # ── Tracing (Langfuse deep traces — ADR 0006's other half, #3017) ─────────
    # Its OWN section, not shared with telemetry.* above, and the reason is reachability
    # rather than taxonomy. `telemetry.*` is host-scoped box config, so the console files
    # it under Box ▸ Telemetry — a `hostOnly` section that never renders in a fleet
    # member's console window (apps/web/src/settings/SettingsSurface.tsx). These four are
    # AGENT-scoped per-agent credentials, and the deployment shape #3017 exists for is a
    # desktop-launched member (`protoagent-server --port … --ui none`) whose only console
    # IS a member window. Filed under Box they would have been as unreachable from the
    # console as they already were from the environment — the same bug, one layer up.
    # So: category "Observability" → Settings ▸ Tracing, which renders in every window.
    # The Telemetry surface keeps a QuickSetting chip on these same four keys (ADR 0048's
    # chip-is-a-shortcut pattern, same fields and same save path), so the two halves of
    # ADR 0006 still meet in one place on the host console.
    # All four stay scope="agent": ADR 0047 D5 keeps secrets at the agent leaf, and a
    # toggle promoted to the Host layer while its credentials stayed here would let a
    # box turn tracing "on" with no keys to turn it on with.
    Field(
        "tracing.enabled",
        "tracing_enabled",
        "Send traces to Langfuse",
        "bool",
        "Tracing",
        "Send each turn's tool calls, model calls and helper agent activity to Langfuse. Usage records "
        "can then link to their detailed trace. Requires the key pair below. Keys set through "
        "environment variables take priority and enable tracing even when this is off.",
        info="Environment overrides: LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY.",
        restart=True,
    ),
    Field(
        "tracing.host",
        "tracing_host",
        "Langfuse URL",
        "string",
        "Tracing",
        "Langfuse service URL, such as https://cloud.langfuse.com. Leave blank to use the URL from the "
        "environment first, then the bundled Docker address. That default works only inside the bundled "
        "Docker setup. An agent started from the desktop needs a reachable URL here or in the "
        "environment. This setting applies only to the keys below. Keys supplied through the "
        "environment always use the environment's URL, never this setting.",
        info="Blank fallback: LANGFUSE_HOST, then http://host.docker.internal:3001. Credentials from "
        "LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY use LANGFUSE_HOST exclusively. See issue #3039.",
        restart=True,
        depends_on={"key": "tracing.enabled"},
        # Where every trace (prompts, tool output) is sent — same reason as model.api_base.
        credential_plane=True,
    ),
    Field(
        "tracing.public_key",
        "tracing_public_key",
        "Langfuse public key",
        "secret",
        "Tracing",
        "Saved in local secret storage and never shown back. Leave blank to keep the saved value.",
        info="Stored in secrets.yaml.",
        restart=True,
        depends_on={"key": "tracing.enabled"},
    ),
    Field(
        "tracing.secret_key",
        "tracing_secret_key",
        "Langfuse secret key",
        "secret",
        "Tracing",
        "Saved in local secret storage and never shown back. Leave blank to keep the saved value.",
        info="Stored in secrets.yaml.",
        restart=True,
        depends_on={"key": "tracing.enabled"},
    ),
    # ── Prompt snapshots (#2243) ──────────────────────────────────────────────
    Field(
        "prompts.capture",
        "prompt_capture_enabled",
        "Capture system prompts",
        "bool",
        "Telemetry",
        "Snapshot the exact system prompt every model call receives, so any turn's prompt "
        "can be inspected via 'View prompt' or /prompt. Stays on this machine. Off = "
        "nothing is recorded and the viewer reports capture disabled.",
        restart=True,
        scope="host",
    ),
    Field(
        "prompts.retention_days",
        "prompt_capture_retention_days",
        "Prompt retention (days)",
        "number",
        "Telemetry",
        "Auto-prune captured prompts older than this on each new capture (0 = keep forever). "
        "The row cap below applies too — whichever is hit first ends the window.",
        minimum=0,
        restart=True,
        scope="host",
    ),
    Field(
        "prompts.max_calls",
        "prompt_capture_max_calls",
        "Prompt retention (calls)",
        "number",
        "Telemetry",
        "Hard ceiling on stored snapshots — only the newest this many calls are kept "
        "(0 = unlimited). On a busy agent this cap, not the day cap, is what ends the "
        "window; GET /api/prompts/last reports which of the two is binding.",
        minimum=0,
        restart=True,
        scope="host",
    ),
    # ── Media output store (#1929) ────────────────────────────────────────────
    Field(
        "media.public",
        "media_public",
        "Serve media without auth",
        "bool",
        "Media",
        "Let anyone open images, audio and video created by tools, without signing in. Off, the "
        "default: each file opens only through its signed link or with an access token. Turn this on "
        "only if every saved media file should be public.",
        info="Path: /media/<file>.",
    ),
    Field(
        "media.retention_days",
        "media_retention_days",
        "Media retention (days)",
        "number",
        "Media",
        "Auto-prune generated media files older than this on each new save (0 = keep forever).",
        minimum=0,
    ),
    Field(
        "media.remote_link_ttl_s",
        "media_remote_link_ttl_s",
        "Remote file-link lifetime (seconds)",
        "number",
        "Media",
        "How long a file link given to outside agents or model clients stays valid. The default is "
        "604,800 seconds (7 days). The maximum is 31,536,000 seconds (1 year). Set 0 to never expire. "
        "Links shown in the console never expire.",
        info="Applies to A2A peers and /v1 clients.",
        minimum=0,
        maximum=31536000,
    ),
    # ── Identity / operator ──────────────────────────────────────────────────
    # `identity.name` stays in FIELDS so it round-trips through the YAML writer AND so it
    # validates/cascades on save, but it's ui_hidden: the dedicated Identity panel (Agent ▸
    # Identity) is its single editor, alongside the persona (SOUL.md). Surfacing it here too
    # would make the same field editable from two places (#1076). The panel saves the name
    # through the canonical /api/settings cascade (a ui_hidden key still saves fine — only
    # build_schema rendering is gated); only SOUL goes via /api/config.
    Field("identity.name", "identity_name", "Agent name", "string", "Identity", ui_hidden=True),
    # Box-wide (#5812): who the operator is is the same for every agent on this machine, so
    # both live in the Host layer and every agent's prompt says who it works for. An agent
    # can still set its own (a client-facing one can blank Operator to get no line).
    Field(
        "identity.operator",
        "identity_operator",
        "Operator",
        "string",
        "Identity",
        "Your name. Every agent on this computer is told it works for you.",
        scope="host",
        placeholder="Your name",
    ),
    Field(
        "identity.org",
        "identity_org",
        "Organization",
        "string",
        "Identity",
        "Your organization, added to the line that tells each agent who it works for.",
        scope="host",
    ),
    # These two predate the ADR 0007 fence and are NOT access control — the copy used to
    # promise a tasks/notes sandbox that no longer exists (tasks went instance-global:
    # the routes take `project_path` and discard it, `operator_api/routes.py`; notes moved
    # to a plugin with its own store). Work folders (`filesystem.projects`) is the one
    # thing that decides what the agent may touch, so say so here — an operator who
    # reads "allowed dirs" as a grant looks in the wrong place for the wrong knob.
    Field(
        "operator.project_dir",
        "operator_project_dir",
        "Project directory",
        "path",
        "Identity",
        "Which folder the console calls 'this project' — it prefills the setup wizard and "
        "shows in runtime status. It does NOT grant the agent access to anything: file "
        "access is Work folders (Tools ▸ Filesystem). Blank = the protoAgent directory.",
    ),
    # Inert, kept for round-trip: its only enforcement was
    # `operator_api.paths.resolve_project_path`, which no in-tree caller invokes anymore.
    # Hidden rather than deleted so existing YAML (and forks reading the key) still load.
    Field(
        "operator.allowed_dirs",
        "operator_allowed_dirs",
        "Allowed project dirs",
        "string_list",
        "Identity",
        "Deprecated and inert — the old operator-console path sandbox, superseded by Work "
        "folders (`filesystem.projects`, ADR 0007). Kept so existing config still loads.",
        ui_hidden=True,
    ),
    Field(
        "auth.token",
        "auth_token",
        "Access token",
        "secret",
        "Identity",
        "Access token for agent connections. Saved in local secret storage. Changes apply immediately.",
        credential_plane=True,
        info="A2A bearer token; stored in secrets.yaml. This is also the operator credential.",
    ),
    # ADR 0066 — a second, narrower credential for cross-instance peers: valid on
    # /a2a + /v1 only, explicitly denied the /api operator surface auth.token can
    # reach. Opt-in (blank = single-token mode, unchanged); set it, then rotate each
    # peer's delegate auth.token to this same value so a leaked/legacy operator
    # bearer can no longer masquerade as a peer (#1504).
    Field(
        "auth.federation_token",
        "federation_token",
        "Token for other agents",
        "secret",
        "Identity",
        "Optional separate token for other agents. It allows agent communication and model "
        "requests, but not operator controls; your access token still allows those controls. "
        "Give outside agents this token instead of your access token. Saved in local secret "
        "storage. Changes apply immediately.",
        credential_plane=True,
        info="A2A credential scoped to /a2a and /v1, denied /api. Stored in secrets.yaml.",
    ),
    # A plugin's Settings group is declared by its manifest (ADR 0019) and rendered
    # via the plugin-fields path in build_schema — same for bundled or external
    # plugins; the generic Test button + guide link come from the manifest (ADR 0059).
    # ── Background jobs (ADR 0050/0070) ──────────────────────────────────────
    Field(
        "background.auto_resume",
        "background_auto_resume",
        "Push-resume on completion",
        "bool",
        "Background",
        "When a background job finishes, immediately start a turn in its original conversation so the agent "
        "reviews the report and briefs you. Off: the report waits until you start the next turn in that "
        "conversation.",
        info="Design reference: ADR 0070.",
    ),
    Field(
        "background.retention_days",
        "background_retention_days",
        "Finished job retention (days)",
        "number",
        "Background",
        "Delete a finished background job and its report once it is older than this and "
        "its result has been delivered to the session that spawned it. Running jobs and "
        "undelivered results are never deleted. 0 = keep forever.",
        minimum=0,
        restart=True,
    ),
    # ── Runtime (restart) ────────────────────────────────────────────────────
    Field(
        "runtime.autostart_on_boot",
        "autostart_on_boot",
        "Start this agent when you sign in",
        "bool",
        "Runtime",
        # Platform-aware (#2470, #6033): infra/autostart installs a LaunchAgent on macOS,
        # a systemd user unit on Linux and a Task Scheduler logon task on Windows; any
        # other platform reports unsupported.
        (
            "Start this agent when you sign in to this computer."
            if sys.platform in _AUTOSTART_INFO
            else "Start this agent when you sign in to this computer. Not available on this system yet; the switch "
            "says so instead of failing silently."
        ),
        restart=True,
        info=_AUTOSTART_INFO.get(sys.platform, ""),
    ),
    Field(
        "runtime.stay_awake",
        "stay_awake",
        "Stay awake while serving",
        "bool",
        "Runtime",
        "Keep this computer from sleeping while protoAgent runs, so paired phones and "
        "other devices can always reach it. On a Mac this applies only on AC power "
        "(on battery the computer sleeps as usual), and a closed laptop lid can still "
        "sleep it. Off = the computer sleeps normally.",
        scope="host",
        restart=True,
    ),
    Field(
        "runtime.memory_ceiling_mb",
        "memory_ceiling_mb",
        "Memory limit (MB)",
        "number",
        "Runtime",
        "Warn when this agent's memory use passes this amount. Set 0 to turn this off. The operating "
        "system provides no memory limit for this process, and macOS does not allow one. Without this "
        "warning, a memory leak may continue until this computer runs out of memory.",
        minimum=0,
        scope="host",
        info="Measures resident memory (RSS).",
    ),
    Field(
        "runtime.memory_ceiling_exit",
        "memory_ceiling_exit",
        "Stop when memory passes the limit",
        "bool",
        "Runtime",
        "Off by default: passing the memory limit only shows a warning. Turn this on only if another "
        "program monitors and restarts the server. The server then stops when it passes the limit. "
        "Stopping during a turn loses that turn, so this is your decision.",
        depends_on={"key": "runtime.memory_ceiling_mb"},
        scope="host",
        info="Exits with code 75 (EX_TEMPFAIL).",
    ),
    # ── Host box-runtime knobs (Host layer, ADR 0047 D8) ─────────────────────
    # Box-wide runtime knobs promoted out of env/CLI into the Host cascade layer.
    # All scope="host": the box default every co-located agent inherits (file > env
    # > default; the matching PROTOAGENT_* env var stays the fallback). Consumed by
    # the host process — a workspace leaf override is a silent no-op (ADR §5).
    # Regrouped into Network / Discovery / Keep-warm sections (bd-2zb) so Host config
    # reads as coherent groups instead of one "Fleet" lump; all map to System below.
    Field(
        "network.bind",
        "bind_host",
        "Listening address",
        "string",
        "Network",
        "Network address the server listens on. 127.0.0.1 accepts connections from this computer only, "
        "the safe default. 0.0.0.0 accepts connections from every network; set an access token first. An "
        "address given when the server starts takes priority.",
        restart=True,
        scope="host",
        credential_plane=True,
        info="Startup flag: --host. Environment fallback: PROTOAGENT_HOST. The access token protects the A2A "
        "endpoint.",
    ),
    # Which reverse proxies' X-Forwarded-* headers to believe (ADR 0121 D3). Passed to uvicorn
    # at boot, and it keys the pairing-claim throttle on the real client, not the proxy.
    Field(
        "network.trusted_proxies",
        "network_trusted_proxies",
        "Trusted reverse proxies",
        "string_list",
        "Network",
        "IP addresses or address ranges of reverse proxies in front of this server, one per line. Only "
        "these proxies, and this computer, may report a visitor's original address. Leave empty unless a "
        "proxy at another address, such as a Docker network or another computer, forwards traffic here. "
        "Without it, every visitor behind that proxy looks like the proxy and they share one limit on "
        "pairing attempts.",
        restart=True,
        scope="host",
        info="Accepts IPs or CIDRs. Controls X-Forwarded-For and X-Forwarded-Proto; loopback is always "
        "trusted. Environment fallback: FORWARDED_ALLOW_IPS.",
    ),
    # The operator's own HTTPS origin for the console (ADR 0121 D2): how a phone WITHOUT
    # Tailscale pairs. Agent-scoped (each agent on a box has its own), hot-reloaded, and on the
    # credential plane (it decides who can reach the sign-in). Validated in `validate_flat`.
    Field(
        "network.public_console_url",
        "public_console_url",
        "Public console URL",
        "string",
        "Network",
        "Your own HTTPS address for this agent's console, such as https://agent.example.com, served by a "
        "proxy you run (Cloudflare Tunnel, nginx or Caddy). When set, Paired devices can pair a phone "
        "without Tailscale. Use https and the site address only, with no path. This requires an access "
        "token: anyone on the internet can reach the sign-in page, so put Cloudflare Access or another "
        "sign-in proxy in front of it. Leave empty to keep the console private.",
        credential_plane=True,
        info="Environment fallback: PROTOAGENT_PUBLIC_CONSOLE_URL.",
    ),
    # A2A_PUBLIC_URL as a setting (#4336): the desktop app has no way to set an env var for
    # its sidecar. Seeded at boot, so it needs a restart. On the credential plane: it is the
    # card URL peers dial with their bearer, so a paired phone or the agent must not move it.
    Field(
        "network.public_url",
        "public_url",
        "Public URL",
        "string",
        "Network",
        "The address other agents and your other devices use to reach this agent, such as "
        "https://box.tailnet.ts.net (Tailscale HTTPS) or http://100.x.y.z:7870. The agent's public "
        "profile shows it. Links in answers, such as images, files and console links, use it instead of "
        "127.0.0.1, so they open on a phone. Other Agents on this computer advertise addresses based on "
        "it. Leave empty if this computer is reached only locally. An environment variable takes priority "
        "when set.",
        restart=True,
        credential_plane=True,
        info="Advertised on the agent card. Agents advertise <this>/agents/<id>. A2A_PUBLIC_URL takes "
        "priority.",
    ),
    # Idle expiry for paired phones (ADR 0121 D2/D5). On the credential plane by section
    # (``devices.*``), so a device-scope caller can't lengthen its own lifetime.
    Field(
        "devices.idle_ttl_days",
        "device_idle_ttl_days",
        "Paired device idle expiry (days)",
        "number",
        "Security",
        "A paired phone or tablet with Limited access expires after this many days without use. It shows "
        "Expired in Paired devices. Pair it again to use it. Set 0 to never expire. Full-access devices never "
        "expire.",
        minimum=0,
    ),
    # Outbound counterpart to the inbound bind interface (ADR 0008). Host-scoped +
    # hot-reloaded (egress.set_allowed_hosts runs on save). string_list → the generic
    # one-per-line editor; no bespoke console code.
    Field(
        "egress.allowed_hosts",
        "egress_allowed_hosts",
        "Websites the agent may reach",
        "string_list",
        "Network",
        "Websites the agent may open, one per line. Start an entry with *. to include subdomains, such as "
        "*.github.com. Leave empty to allow any public website; a built-in guard still blocks private, "
        "local and cloud-metadata addresses. When set, only listed websites are allowed. Your configured "
        "model gateway is always allowed, so you do not need to list it. This list also sets the "
        "OpenShell sandbox network policy.",
        scope="host",
        credential_plane=True,
        info="Applies to fetch_url. The guard blocks SSRF targets. The model gateway is set in Connections.",
    ),
    Field(
        "fleet.member_restart_enabled",
        "fleet_member_restart_enabled",
        "Let the managing agent restart Agents",
        "bool",
        "Network",
        "Let the managing agent ask for approval to start or restart one local agent while it is "
        "idle. Agents you stopped stay stopped.",
        scope="host",
        info="The managing agent is the fleet hub.",
    ),
    Field(
        "fleet.health.enabled",
        "fleet_health_enabled",
        "Monitor Agents' health",
        "bool",
        "Network",
        "Notify the managing agent's inbox when an agent exits, stops responding, gets stuck or "
        "recovers. Automatic recovery requires the separate restart setting.",
        scope="host",
    ),
    Field(
        "fleet.health.interval_seconds",
        "fleet_health_interval_seconds",
        "Health check interval (seconds)",
        "number",
        "Network",
        "Seconds between the managing agent's health checks of Agents.",
        minimum=1,
        scope="host",
    ),
    Field(
        "fleet.health.failure_threshold",
        "fleet_health_failure_threshold",
        "Failed checks before notification",
        "number",
        "Network",
        "Failed checks in a row before you are notified that an agent is not responding.",
        minimum=1,
        scope="host",
    ),
    Field(
        "fleet.health.restart_dead",
        "fleet_health_restart_dead",
        "Restart crashed Agents",
        "bool",
        "Network",
        "Restart local agents that are set to start automatically, within the limits below. Agents "
        "you stopped stay stopped.",
        scope="host",
    ),
    Field(
        "fleet.health.max_attempts",
        "fleet_health_max_attempts",
        "Restart attempt limit",
        "number",
        "Network",
        "Maximum restart attempts within the restart window. After that, you are notified and "
        "restarts stop.",
        minimum=1,
        scope="host",
    ),
    Field(
        "fleet.health.window_seconds",
        "fleet_health_window_seconds",
        "Restart window (seconds)",
        "number",
        "Network",
        "Recent period used to count restart attempts. Starts that succeed but do not last are "
        "counted too.",
        minimum=1,
        scope="host",
        info="Rolling window.",
    ),
    Field(
        "fleet.health.backoff_seconds",
        "fleet_health_backoff_seconds",
        "Wait between restarts (seconds)",
        "number",
        "Network",
        "Minimum wait between restart attempts. A retry runs at the first health check after the "
        "wait.",
        minimum=0,
        scope="host",
    ),
    Field(
        "fleet.port_base",
        "fleet_port_base",
        "First agent port",
        "number",
        "Network",
        "Starting network port for Agents on this computer. Each agent uses the next port up, "
        "unless it has its own port.",
        minimum=1,
        maximum=65535,
        restart=True,
        scope="host",
        info="TCP. Agents get port_base+1, +2, …",
    ),
    Field(
        "fleet.discovery.port_min",
        "discovery_port_min",
        "Discovery scan: min port",
        "number",
        "Discovery",
        "Lowest port, included, that agent discovery checks on your local network or tailnet.",
        minimum=1,
        maximum=65535,
        scope="host",
    ),
    Field(
        "fleet.discovery.port_max",
        "discovery_port_max",
        "Discovery scan: max port",
        "number",
        "Discovery",
        "High end (inclusive) of the discovery port window.",
        minimum=1,
        maximum=65535,
        scope="host",
    ),
    Field(
        "fleet.discovery.mdns",
        "discovery_mdns",
        "Local network discovery",
        "bool",
        "Discovery",
        "Announce this agent on your local network and find other agents there automatically. Off "
        "by default, for privacy and security: the agent stays quiet on the network unless you "
        "turn this on. Tailnet discovery and manual registration work either way. The Agents list "
        "for this computer is unaffected, because it reads agents from disk.",
        scope="host",
        info="Uses the mDNS/Bonjour service _protoagent._tcp. Default set in #1802.",
    ),
    Field(
        "fleet.warm.max",
        "fleet_max_warm",
        "Running agents limit",
        "number",
        "Keep-warm",
        "Maximum Agents kept running at once. Beyond this, the least recently active agents are "
        "stopped. Set 0 for no limit.",
        minimum=0,
        scope="host",
        info="Least-recently-used (LRU) eviction. Environment fallback: PROTOAGENT_FLEET_MAX_WARM.",
    ),
    Field(
        "fleet.warm.grace_seconds",
        "fleet_warm_grace_seconds",
        "Recent-use protection (seconds)",
        "number",
        "Keep-warm",
        "Do not stop an agent used within this many seconds, because it may be in the middle of a "
        "turn. Set 0 to always stop the least recently used agent.",
        minimum=0,
        scope="host",
        info="Environment fallback: PROTOAGENT_FLEET_WARM_GRACE.",
    ),
    Field(
        "fleet.autostart",
        "fleet_autostart",
        "Agents to start automatically",
        "string_list",
        "Keep-warm",
        "Agents, by ID or display name, that the managing agent starts or restarts when it starts. "
        "After a container is recreated or this computer restarts, these Agents come back "
        "automatically instead of waiting for you to start them. One per line.",
        restart=True,
        scope="host",
        info="Environment fallback: PROTOAGENT_FLEET_AUTOSTART, comma-separated.",
    ),
    Field(
        "developer.channel",
        "developer_channel",
        "Developer channel",
        "select",
        "Developer",
        "Which pre-release features this instance exposes (ADR 0068). `prod` = released "
        "features only; `beta` = opt-in previews; `dev` = everything, incl. in-progress "
        "work. The dev sandbox instance defaults to `dev`. Env fallback: PROTOAGENT_CHANNEL.",
        options=["prod", "beta", "dev"],
    ),
    # ── Secrets manager (ADR 0080) — pull env vars from an external manager ──
    Field(
        "secrets_manager.enabled",
        "secrets_manager_enabled",
        "Pull secrets from a manager",
        "bool",
        "Secrets manager",
        "Get secrets from Infisical at startup, when settings reload and at each refresh "
        "interval, and make them available as environment variables. An environment variable "
        "you set yourself still takes priority. Secrets saved in local secret storage take "
        "priority over everything.",
        info="Values fill the environment fallback tier. Local secret storage is secrets.yaml.",
    ),
    Field(
        "secrets_manager.provider",
        "secrets_manager_provider",
        "Provider",
        "select",
        "Secrets manager",
        options=["infisical"],
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.host",
        "secrets_manager_host",
        "Server URL",
        "string",
        "Secrets manager",
        "Infisical Cloud (https://us.infisical.com / https://eu.infisical.com) or your self-hosted instance URL.",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.project_id",
        "secrets_manager_project_id",
        "Project ID",
        "string",
        "Secrets manager",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.environment",
        "secrets_manager_environment",
        "Environment",
        "string",
        "Secrets manager",
        "The Infisical environment to use, such as dev, staging or prod. The development "
        "test agent can use a different environment from your main agent.",
        info="Value is the environment slug.",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.path",
        "secrets_manager_path",
        "Secret path",
        "string",
        "Secrets manager",
        "Folder to pull (subfolders included when recursive is on).",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.recursive",
        "secrets_manager_recursive",
        "Include subfolders",
        "bool",
        "Secrets manager",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.client_id",
        "secrets_manager_client_id",
        "Machine identity client ID",
        "secret",
        "Secrets manager",
        "Infisical sign-in ID for this computer. Saved in local secret storage and never "
        "shown back. You can set it as an environment variable instead.",
        info="Universal-auth machine identity. Stored in secrets.yaml. Environment variable: "
        "INFISICAL_CLIENT_ID.",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.client_secret",
        "secrets_manager_client_secret",
        "Machine identity client secret",
        "secret",
        "Secrets manager",
        "Saved in local secret storage and never shown back. You can set it as an environment "
        "variable instead. This ID and secret are the only secrets that must stay on this "
        "computer. Everything else can live in Infisical.",
        info="Stored in secrets.yaml. Environment variable: INFISICAL_CLIENT_SECRET.",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.refresh_seconds",
        "secrets_manager_refresh_seconds",
        "Refresh interval (seconds)",
        "number",
        "Secrets manager",
        "Check the manager again on this interval, so rotated keys take effect without a "
        "restart. Set 0 to check only at startup and when settings reload.",
        minimum=0,
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.required",
        "secrets_manager_required",
        "Required at startup",
        "bool",
        "Secrets manager",
        "Don't start if the manager can't be reached. By default the agent warns and starts "
        "with the keys it already has.",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.override_env",
        "secrets_manager_override_env",
        "Prefer the manager's values",
        "bool",
        "Secrets manager",
        "By default, a key already set on this computer is used instead of the manager's "
        "value. Turn this on to use the manager's value, so rotated keys take effect.",
        info="Pre-existing environment variables shadow manager values unless this is on.",
        depends_on={"key": "secrets_manager.enabled"},
    ),
    Field(
        "secrets_manager.timeout_seconds",
        "secrets_manager_timeout_seconds",
        "Fetch timeout (seconds)",
        "number",
        "Secrets manager",
        minimum=1,
        depends_on={"key": "secrets_manager.enabled"},
    ),
    # ── Security ─────────────────────────────────────────────────────────────
    Field(
        "security.redact_tool_output",
        "security_redact_tool_output",
        "Redact secrets from tool output",
        "bool",
        "Security",
        "Scrub credential patterns (OpenAI keys, GitHub tokens, Bearer headers, "
        "env-var assignments, and secrets-manager values) from tool output before "
        "it reaches the model, session transcript, and checkpoints. Audit logging "
        "is always redacted regardless of this flag. Disable only for debugging a "
        "credential issue where you need the raw tool output.",
    ),
    # ── Plugins ──────────────────────────────────────────────────────────────
    Field(
        "plugins.allow_unbundled_deps",
        "plugins_allow_unbundled_deps",
        "Install unbundled plugin deps (desktop)",
        "bool",
        "Plugins",
        "Let the desktop app install the Python packages a plugin needs, instead of refusing them. "
        "Packages are installed in a folder for this agent. Off by default, because installed packages "
        "can run code. Has no effect outside the packaged desktop app.",
        info="Installs declared pip dependencies as pure-Python wheels into a per-instance folder. See ADR "
        "0093.",
    ),
    # ── Project onboarding (#2555) ───────────────────────────────────────────
    Field(
        "onboarding.enabled",
        "onboarding_enabled",
        "Enable project onboarding",
        "bool",
        "Project onboarding",
        "Surfaces the onboarding tools and the fields below. The CONSENT is those "
        "fields, not this switch: with no allowed sources nothing can be cloned, and "
        "with no root a local folder is registered only when you approve it on a card. "
        "Turn this off to remove the onboarding surface entirely.",
    ),
    Field(
        "onboarding.root",
        "onboarding_root",
        "Onboarding root",
        "path",
        "Project onboarding",
        "Clones land here, and existing local directories can be registered only "
        "if they resolve under this directory — widen it to let the agent register more.",
        depends_on={"key": "onboarding.enabled"},
    ),
    Field(
        "onboarding.allow",
        "onboarding_allow",
        "Allowed sources",
        "string_list",
        "Project onboarding",
        "Repository source patterns, written as website/owner/repository, for any Git service. For example, "
        "github.com/protoLabsAI/* or gitlab.com/acme/*. Only repositories matching a pattern can be cloned. "
        "Registering a local folder only needs the onboarding root.",
        info="Uses the same pattern matching as plugins.sources.allow.",
        depends_on={"key": "onboarding.enabled"},
    ),
    Field(
        "onboarding.write_default",
        "onboarding_write_default",
        "Register writable by default",
        "bool",
        "Project onboarding",
        "When on, onboarded projects are registered read-write; when off (default), "
        "read-only unless the agent explicitly requests write access.",
        depends_on={"key": "onboarding.enabled"},
    ),
    Field(
        "onboarding.approve_outside_root",
        "onboarding_approve_outside_root",
        "Ask before registering outside the root",
        "bool",
        "Project onboarding",
        "When the agent asks to register a local folder outside the onboarding root (or any "
        "folder, when no root is set), show "
        "you an approval card for that one folder (allow read-only / read-write / deny) "
        "instead of refusing. Never auto-approved by bypass mode. System, home and "
        "credential directories are refused either way. Off = always refuse.",
        depends_on={"key": "onboarding.enabled"},
    ),
]

# Knowledge domain sub-sections (console grouping). The Knowledge fields are declared with
# section "Knowledge" above for locality; here we split that one 22-field wall into three
# scannable accordion groups — Recall (retrieval), Ingestion (import/chunking), History
# (checkpoints) — all still under the Knowledge domain (see _SECTION_CATEGORY). One map, so
# the split is reviewable in one place instead of scattered across 22 field definitions.
_KNOWLEDGE_SUBSECTION = {
    # Recall — what the agent retrieves into context, and how.
    "knowledge.top_k": "Recall",
    "knowledge.inject_namespaces": "Recall",
    "knowledge.inject_min_trust": "Recall",
    "knowledge.hot_write_confirm": "Recall",
    "knowledge.scope": "Recall",
    "knowledge.embeddings": "Recall",
    "knowledge.embed_model": "Recall",
    "knowledge.recall_preview_chars": "Recall",
    "knowledge.vector_k": "Recall",
    "knowledge.rrf_k": "Recall",
    "knowledge.min_score": "Recall",
    "skills.top_k": "Recall",  # skills surfaced into context — a recall-count sibling
    "context.budget_pct": "Recall",  # the ceiling on everything Recall puts in the prompt (ADR 0108 D6)
    "context.prior_sessions": "Recall",  # which sessions the digest recalls each turn (ADR 0108 D9)
    "memory.max_sessions": "Recall",  # how many of them the digest lists
    "memory.max_tokens": "Recall",  # and the ceiling on the rendered block
    # Ingestion — bringing documents in (extraction, chunking, enrichment).
    "knowledge.transcribe_model": "Ingestion",
    "knowledge.image_describe_model": "Ingestion",
    "knowledge.chunk_max_chars": "Ingestion",
    "knowledge.chunk_overlap_chars": "Ingestion",
    "knowledge.contextual_enrichment": "Ingestion",
    "knowledge.attach_inline_budget": "Ingestion",
    "knowledge.facts": "Ingestion",
    # History — conversation checkpoints + retention/harvest.
    "checkpoint.db_path": "History",
    "checkpoint.keep_per_thread": "History",
    "checkpoint.max_age_days": "History",
    "checkpoint.prune_interval_hours": "History",
    "checkpoint.harvest_enabled": "History",
    "checkpoint.vacuum": "History",
    "checkpoint.vacuum_legacy_on_start": "History",
    "checkpoint.prune_on_write": "History",
    "checkpoint.offload_media": "History",
    "checkpoint.alert_db_mb": "History",
    "checkpoint.alert_thread_mb": "History",
}
for _f in FIELDS:
    if _f.key in _KNOWLEDGE_SUBSECTION:
        _f.section = _KNOWLEDGE_SUBSECTION[_f.key]

# Legacy declarations still round-trip; the role editor owns their UI.
for _f in FIELDS:
    if _f.key in MODEL_ROLE_CHAIN_KEYS or _f.key == "routing.fallback_models":
        _f.ui_hidden = True

_MODEL_ROLES = (
    ("main", "model.name", "model_name", "Main", "Main and aux", ""),
    ("aux", "routing.aux_model", "aux_model", "Fast model", "Main and aux", "main"),
    ("compaction", "compaction.model", "compaction_model", "Compaction", "Memory", "aux"),
    ("harvest", "memory.harvest_model", "memory_harvest_model", "Harvest", "Memory", "aux"),
    ("facts", "memory.facts_model", "memory_facts_model", "Facts", "Memory", "harvest"),
    ("memory_select", "memory.select_model", "memory_select_model", "Memory selection", "Memory", "aux"),
    ("memory_gist", "memory.gist_model", "memory_gist_model", "Chat gist", "Memory", "aux"),
    ("goal_eval", "goal.eval_model", "goal_eval_model", "Goal verification", "Checks", "aux"),
    ("soul_drift_judge", "soul.drift.judge.model", "soul_drift_judge_model", "Drift judge", "Checks", "aux"),
    ("image_describe", "knowledge.image_describe_model", "image_describe_model", "Image describe", "Media", "main"),
)
_MODEL_ROLE_COPY = {
    "main": (
        "Models to try in order.",
        "",
    ),
    "aux": (
        "One model, or a list to try in order. Leave blank to use the main model.",
        "Inherits the main role.",
    ),
    "compaction": (
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: compaction → aux → main.",
    ),
    "harvest": (
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: harvest → aux → main.",
    ),
    "facts": (
        "One model, or a list to try in order. Leave blank to use the memory harvest model, then the fast "
        "model, then the main model.",
        "Inheritance: facts → harvest → aux → main.",
    ),
    "memory_select": (
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: memory_select → aux → main.",
    ),
    "memory_gist": (
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: memory_gist → aux → main.",
    ),
    "goal_eval": (
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: goal_eval → aux → main.",
    ),
    "soul_drift_judge": (
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: soul_drift_judge → aux → main.",
    ),
    "image_describe": (
        "One model, or a list to try in order. Leave blank to use the main model.",
        "Inherits the main role.",
    ),
}
_legacy_fields = {f.key: f for f in FIELDS}
FIELDS.extend(
    Field(
        key, attr, label, "model_chain", "Model roles",
        _MODEL_ROLE_COPY[role][0],
        info=_MODEL_ROLE_COPY[role][1],
        options_source="slot_models",
        scope=_legacy_fields[key].scope if key in _legacy_fields else "agent",
        role=role, subhead=subhead, inherits=parent,
    )
    for role, key, attr, label, subhead, parent in _MODEL_ROLES
)

# Registry overrides are consumed only by the specialized Model roles editor.
FIELDS.append(
    Field(
        "subagents", "subagent_overrides", "Helper agent overrides", "dict", "Model roles",
        "Change selected settings for registered helper agents, including their working and final-response "
        "generation profiles. Other settings stay unchanged.",
        info="The override keys include profile and final_profile. See ADR 0128.",
    )
)

_BY_KEY = {f.key: f for f in FIELDS}
_SECRET_KEYS = {f.key for f in FIELDS if f.type == "secret"}
_HOST_KEYS = {f.key for f in FIELDS if getattr(f, "scope", "agent") == "host"}


def host_keys() -> set[str]:
    """Dotted keys whose home/default cascade layer is the Host file (ADR 0047
    ``scope=="host"``). The write path filters host-layer saves to these so the
    host file can't accumulate agent-only settings (D1/D4)."""
    return set(_HOST_KEYS)


# ADR 0121 D4 — whole config sections on the credential plane, matched by PREFIX so a key
# added later (S7.1's ``network.trusted_proxies``, S7.3's ``devices.idle_ttl_days``, S7.4's
# ``network.public_console_url``) is covered the day it lands, with no Field flag to forget:
#   auth / network / devices — who can get in (tokens, bind, proxies, public URL, device policy);
#   egress — the outbound half of the tool sandbox boundary;
#   secrets_manager — where secrets (the bearer's env fallback among them) are hydrated from:
#     the config twin of the `/api/secrets/*` routes the middleware ceiling refuses;
#   plugins — install/enable lists: the config twin of the plugin-lifecycle routes.
#   mcp / delegates / lifecycle_hooks / acp — COMMANDS the server runs (MCP servers, delegate
#     and ACP agent executables, event hooks): host code that outlives a revoke, the config
#     twin of the `/api/mcp/servers*` routes. ``filesystem.editor_command`` is flagged on its
#     Field for the same reason.
#   providers — model connections, whose ``base_url`` is where every prompt goes (the
#     `/api/config/providers` routes check that field the same way). ``model.api_base`` and
#     ``tracing.host`` are flagged on their Fields for the same reason.
# ``A2A_ALLOWED_ORIGINS`` / ``PROTOAGENT_TRUSTED_HOSTS`` are env-only today (no config key),
# so the config write path can't reach them; S7.4 folds the public origin in via network.*.
CREDENTIAL_PLANE_SECTIONS: tuple[str, ...] = (
    "auth",
    "network",
    "devices",
    "egress",
    "secrets_manager",
    "plugins",
    "mcp",
    "delegates",
    "lifecycle_hooks",
    "acp",
    "providers",
)
_CREDENTIAL_PLANE_KEYS = frozenset(f.key for f in FIELDS if f.credential_plane)


def is_credential_plane_key(key: str) -> bool:
    """True when writing dotted config ``key`` changes who can get in (ADR 0121 D4)."""
    k = str(key or "").strip()
    if k in _CREDENTIAL_PLANE_KEYS:
        return True
    if any(k == s or k.startswith(s + ".") for s in CREDENTIAL_PLANE_SECTIONS):
        return True
    # A PARENT of a flagged key (``filesystem`` written as a whole dict) reaches it too.
    return any(f.startswith(k + ".") for f in _CREDENTIAL_PLANE_KEYS) if k else False


def _flatten_keys(doc: Any, prefix: str = "") -> list[str]:
    """Dotted leaf paths of a nested update. An empty dict yields its own path (it can
    replace a section), a non-dict value is a leaf."""
    if not isinstance(doc, dict):
        return [prefix] if prefix else []
    if not doc and prefix:
        return [prefix]
    out: list[str] = []
    for k, v in doc.items():
        out.extend(_flatten_keys(v, f"{prefix}.{k}" if prefix else str(k)))
    return out


def credential_plane_keys(updates: Any, *, nested: bool = False) -> list[str]:
    """The credential-plane keys an update would write (ADR 0121 D4), sorted.

    ``nested=False``: a flat ``{dotted.key: value}`` payload (``POST /api/settings``) — or a
    plain list of keys (``/api/settings/reset``). ``nested=True``: a nested YAML-shaped dict
    (``POST /api/config``, the setup wizard's finish). Empty = the write is allowed for a
    ``device``-scope caller."""
    if nested:
        keys = _flatten_keys(updates)
    elif isinstance(updates, dict):
        keys = [str(k) for k in updates]
    else:
        keys = [str(k) for k in (updates or [])]
    return sorted({k for k in keys if is_credential_plane_key(k)})


def is_secret_key(key: str) -> bool:
    """True for a secret-typed FIELD (ADR 0047 D5 — secrets are agent-leaf only,
    never written to the non-secret Host file)."""
    return key in _SECRET_KEYS


# Top-level config sections that deliberately have NO FIELDS entries, and so render
# NOWHERE in the console Settings surface (#2598).
#
# FIELDS drives Settings. A section that exists in LangGraphConfig and round-trips through
# YAML but has no Field is invisible: the feature ships and no operator can find or enable
# it without hand-editing YAML. That is almost never what anyone intends — it has happened
# twice, once caught by an operator noticing an empty panel (ADR 0080) and once by review.
#
# The exemption is real for these four: each is a nested dict or a LIST of dicts, which the
# Field shapes (including string_list) cannot express. But it has to be GRANTED here rather
# than self-served in a test body, which is how the last one slipped through — the golden
# went red, a section name was appended to a set literal inside the test, and the suite went
# green with the feature unreachable.
#
# Before adding to this tuple: the bar is "this shape genuinely cannot be a Field", NOT
# "the golden test went red". Add a Field per knob instead; that is the fix in nearly every
# case. If you do add one, say here why the shape defeats Field.
SETTINGS_EXEMPT_SECTIONS: tuple[str, ...] = (
    "subagents",  # nested per-subagent dicts, emitted by config_io §B
    "plugins",  # plugins.* install/enable knobs, emitted by config_io §B
    "lifecycle_hooks",  # ADR 0074 — a LIST of hook dicts
    "projects",  # ADR 0095 — a LIST of managed-project dicts
)


def sections_without_settings_fields(emitted_sections) -> list[str]:
    """Emitted config sections that would render nowhere in Settings (#2598).

    ``emitted_sections`` is the top-level key set ``config_to_dict`` produces. Returns the
    ones that have neither a FIELDS entry nor a granted exemption — i.e. shipped, but
    unreachable from the console.
    """
    field_sections = {f.key.split(".", 1)[0] for f in FIELDS}
    return sorted(set(emitted_sections) - field_sections - set(SETTINGS_EXEMPT_SECTIONS))


# Reset-to-inherited treats the model contract as ONE decision (#2528): name,
# provider, and api_base only validate as a coherent set, so popping one key
# alone pins the inherited value against a still-overridden sibling and the
# graph rebuild refuses the combination — the reset then rolls back forever.
MODEL_RESET_GROUP: tuple[str, str, str] = ("model.name", "model.provider", "model.api_base")


def expand_reset_keys(keys: list[str]) -> list[str]:
    """Expand coupled keys for a reset: any model-group member pulls in the whole
    group (order-stable, deduped); unrelated keys pass through untouched."""
    out = list(dict.fromkeys(keys))
    if any(k in MODEL_RESET_GROUP for k in out):
        out.extend(g for g in MODEL_RESET_GROUP if g not in out)
    return out


def is_known_key(key: str) -> bool:
    """True iff ``key`` is a known core or plugin-declared settings key. The
    reset path uses this as an existence-only gate (a reset has no value, so the
    per-type ``validate_flat`` checks don't apply)."""
    if key in _BY_KEY:
        return True
    return any(full == key for _, full, _, _ in _plugin_field_specs())


def is_hidden_setting(key: str, hidden: list[str] | None) -> bool:
    """``settings.hidden`` (#2172) — True when ``key`` is covered by the operator's
    hide list: an exact dotted key, or anything under a listed group prefix
    ("goal" hides every ``goal.*`` field; plugin groups like "careercoach" work the
    same). Used by ``build_schema`` (never rendered) and the settings write/reset
    APIs (never changed from the UI) — the two-point ``tools.hidden`` pattern."""
    return any(key == h or key.startswith(h + ".") for h in (hidden or []))


def _plugin_field_specs():
    """Plugin-declared settings fields (ADR 0019) as (schema, full_key, key, spec)
    — ``full_key`` is the dotted YAML path ``<section>.<key>`` the save writes to.
    Best-effort; empty when no plugin declares settings."""
    try:
        from graph.plugins.pconfig import live_plugin_config_schemas

        out = []
        for sch in live_plugin_config_schemas():
            for spec in sch.settings:
                key = spec.get("key")
                if key:
                    out.append((sch, f"{sch.section}.{key}", key, spec))
        return out
    except Exception:  # noqa: BLE001 — plugin discovery is best-effort
        return []


def _plugin_group(sch, spec) -> str:
    return spec.get("group") or sch.section.replace("_", " ").title()


# Settings categories — the DOMAIN each flat section routes to (ADR 0048, ratified
# 2026-06-28). The category IS the domain, so the data model and the console sidenav
# speak the same axis (the earlier scope-vs-category disagreement is gone). Scope
# (host vs agent) is a per-field badge (ADR 0047), NOT a category. Order here is the
# domain order the console renders. Unknown sections (notably plugin-contributed ones,
# ADR 0019) default to "Plugins" (the Integrations surface).
_CATEGORY_ORDER = [
    "Identity",
    "Model",
    "Behavior",
    "Capabilities",
    "Knowledge",
    "Observability",
    "Secrets",
    "Publish",
    "Plugins",
    "Box",
]
_SECTION_CATEGORY = {
    # Identity — who the agent is (name + persona live in the dedicated Identity panel;
    # these are the operator/org/access fields rendered beneath it).
    "Identity": "Identity",
    # Model & runtime — the runtime selector (ADR 0033 D1, amended) leads, then the LLM
    # connection, sampling, and cache. The runtime lives here, not in Behavior, because it
    # decides whether the model config is even required (create_llm's ACP-only fallback).
    "Model & runtime": "Model",
    "Model roles": "Model",
    "Model passthrough": "Model",
    "Favorite models": "Model",  # /model quick-switch pins (#1957)
    "Routing": "Model",
    "Caching": "Model",
    # Behavior — how the agent thinks, loops, and decides.
    "Goal mode": "Behavior",
    # Room (#3042) — the `@name` group chat's bounds. Behavior, not Capabilities: `@`
    # addressing is always available; these only say how far one address may run.
    "Room": "Behavior",
    # Chat (#4570) — the empty-chat starter-chip presentation. A conversational-surface
    # knob, so it sits in Behavior alongside Room.
    "Chat": "Behavior",
    "Self-improvement": "Behavior",
    # Watches (ADR 0067) sit beside Goal mode, not inside it: the two are independent
    # dispositions (drive vs. supervise) and each has its own enable flag.
    "Watches": "Behavior",
    "Compaction": "Behavior",
    "Middleware": "Behavior",
    "Background": "Behavior",
    "Runtime": "Box",
    # Capabilities — the sharing/tier knobs for what the agent is wired to (the rich
    # Tools/MCP/Skills/Subagents/Delegates managers are bespoke console panels).
    "Skills": "Capabilities",
    "MCP": "Capabilities",
    "Filesystem": "Capabilities",
    "Tools": "Capabilities",
    # Provider choices use the existing schema-driven Behavior panel.
    "Web": "Behavior",
    # Project onboarding (#2555) — operator-consented clone+register space.
    "Project onboarding": "Capabilities",
    # Knowledge — recall / RAG config, split into sub-sections (see _KNOWLEDGE_SUBSECTION).
    "Recall": "Knowledge",
    "Ingestion": "Knowledge",
    "History": "Knowledge",
    # Memory — the shared-operator-profile toggle (ADR 0125 P2-G1). A privacy/trust
    # disposition (does this agent see the operator's standing profile?), so it routes
    # to Behavior like Security, NOT to the Knowledge recall-tuning group. Mapped
    # explicitly so the core-section→category guard stays honest.
    "Memory": "Behavior",
    # Observability — the AGENT-scoped half of ADR 0006 (#3017). The Langfuse credentials
    # are per-agent, so they must render in a fleet member's console window; "Box" below is
    # host-console-only, which is exactly where tracing was unreachable before. The
    # box-wide SQL rollup (`telemetry.*`) stays under Box.
    "Tracing": "Observability",
    "Spend cap": "Behavior",
    "Quiet hours": "Behavior",
    "Notifications": "Behavior",
    "Decisions": "Behavior",
    # Secrets — the external secrets manager (ADR 0080); the console renders this
    # category as its own sidenav section with a status/test/sync card.
    "Secrets manager": "Secrets",
    # Security — runtime security controls (tool-output redaction, egress, callbacks).
    # Mapped to Behavior rather than a standalone category: it's a runtime knob, not
    # an integration or infrastructure surface.
    "Security": "Behavior",
    # Unattended approvals (ADR 0124 D5) — what a turn nobody is watching may approve for
    # itself. A runtime disposition like Security, so it sits in Behavior.
    "Unattended approvals": "Behavior",
    # Plugins — the one core FIELD under the Plugins surface (ADR 0093 opt-in). Mapped
    # explicitly (not via the default) so the core-section guard stays honest.
    "Plugins": "Plugins",
    # Box — operational config rendered on the host console: the telemetry store + prompt
    # capture policy and the host box-runtime knobs (network / discovery / keep-warm,
    # ADR 0047 D8) are host-scoped. Telemetry's fleet-trace export is the one agent-scoped
    # field here; Box ▸ Telemetry exposes it through its own agent-layer shortcut (#3032).
    "Telemetry": "Box",
    "Network": "Box",
    "Discovery": "Box",
    "Keep-warm": "Box",
    # Developer — pre-release feature gating (ADR 0068). The channel this instance runs on;
    # the flags themselves live in a device-local Developer panel, not the schema.
    "Developer": "Behavior",
    # Persona — the SOUL/self-edit toggle (ADR 0081). Belongs with Identity (name + persona).
    # soul.self_edit_enabled is ui_hidden today, so this doesn't render yet — but mapping it
    # explicitly keeps it OUT of the Plugins default (it's core, not a plugin section).
    "Persona": "Identity",
    # Media — the core media store (registry.save_media, #1929): tool-generated image/audio/
    # video exposure + retention. INTERIM: mapped to Plugins so it stays reachable, because
    # Capabilities has no schema panel yet. It moves to Capabilities under the settings-IA
    # rework's Decision A (docs/dev/settings-ia-target.md) once that panel lands. Explicit so
    # a CORE section is never silently swept into Integrations by the default below (D5).
    "Media": "Plugins",
    # Discord / Google / GitHub / other PLUGIN-contributed sections → "Plugins" (the default),
    # the Integrations surface. Only genuinely plugin sections may rely on the default —
    # every CORE section (declared by a FIELDS entry) must be mapped explicitly above; a test
    # enforces this so a new core section can't strand itself under Integrations by accident.
}


def _category_for(section: str) -> str:
    return _SECTION_CATEGORY.get(section, "Plugins")


def _resolve_dotted(doc: dict | None, dotted: str) -> bool:
    """True iff ``dotted`` (e.g. ``"prompt_cache.warm.enabled"``) resolves in ``doc``."""
    cur: Any = doc
    if not isinstance(cur, dict):
        return False
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def _value_at(doc: dict | None, dotted: str) -> tuple[bool, Any]:
    """``(found, value)`` for ``dotted`` in ``doc``."""
    cur: Any = doc
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _source_for(key: str, agent_doc: dict | None, host_doc: dict | None) -> str:
    """Which cascade layer the live value came from (ADR 0047): the agent leaf if it
    sets the key, else the Host layer, else the App default. Drives the UI's
    inherited-vs-overridden badge."""
    if _resolve_dotted(agent_doc, key):
        return "agent"
    if _resolve_dotted(host_doc, key):
        return "host"
    return "default"


def build_schema(
    config,
    *,
    model_options: list[str] | None = None,
    # Cross-provider, `<provider>:<model>`-qualified options for every model slot —
    # `model.name` included since ADR 0106, because the lead model names its connection
    # like any other slot rather than belonging to a single `model.provider`.
    slot_model_options: list[str] | None = None,
    agent_doc: dict | None = None,
    host_doc: dict | None = None,
    # Diagnostics want the fields a FORM does not (ADR 0106 retires model.api_base /
    # api_key / provider from rendering, and agent_runtime was already hidden) — those
    # keys still exist, still round-trip, and are still inherited through the Host layer,
    # so "where does this value come from?" must still be able to answer for them.
    # Rendering paths keep the default and never see them.
    include_hidden: bool = False,
    # On the host console (#5812): host-scoped key → the labels of the fleet members whose
    # own config sets it, so a box-wide setting can say who doesn't follow it.
    set_by_agents: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Return the settings schema grouped by section, with current values.

    Each group carries a ``category`` (ADR 0020) so the console can present a
    category sub-nav instead of a flat scroll. Groups are ordered by category
    (``_CATEGORY_ORDER``), then by their first appearance in ``FIELDS``.

    Secrets report ``value: ""`` plus ``is_set`` rather than echoing the secret.
    """
    defaults = type(config)()
    # ACP options are config-aware (ADR 0033): built-ins + any user-registered
    # `acp.agents.<id>`, so a custom coding agent shows in the runtime + aux-model
    # dropdowns. Empty config ⇒ exactly ACP_MODEL_OPTIONS (the built-in list).
    acp_opts = acp_runtime_options(getattr(config, "acp_agents", None))
    # Operator hide list (#2172): dropped from the schema entirely — the write path
    # refuses these keys too (validate_flat / reset), so gone means gone.
    hidden = list(getattr(config, "settings_hidden", None) or [])
    # A rejected YAML value (or deletion) didn't supply the live value, even
    # when the raw leaf still contains the key. Only the loader knows which won.
    baseline_keys = getattr(config, "_approval_baseline_keys", ())
    groups: dict[str, dict[str, Any]] = {}
    for f in FIELDS:
        if f.ui_hidden and not include_hidden:
            continue  # in FIELDS for config round-trip, but a dedicated panel owns the UI (#1076)
        if is_hidden_setting(f.key, hidden):
            continue  # settings.hidden (#2172) — never rendered, never toggleable back on
        current = getattr(config, f.attr, None)
        entry: dict[str, Any] = {
            "key": f.key,
            "label": f.label,
            "type": f.type,
            # Only meaningful for `type: "path"` — whether Browse… ends on a folder or a
            # file. Always emitted so the client can read it without a type check.
            "path_kind": f.path_kind,
            # Only meaningful for `type: "path"` — render a list of paths (one row each),
            # still saved as one "\n"-joined string. Always emitted, like path_kind.
            "multiple": f.type == "path" and f.multiple,
            "section": f.section,
            "description": f.description,
            "restart": f.restart,
            "options": (
                (slot_model_options or model_options or [])
                if f.options_source == "slot_models"
                else (model_options or [])
                if f.options_source == "models"
                else (model_options or []) + acp_opts
                if f.options_source == "models+acp"
                else ["native", *acp_opts]
                if f.options_source == "runtime"
                else _PROVIDER_OPTIONS
                if f.options_source == "providers"
                else list(f.options)
            ),
            "default": _jsonable(getattr(defaults, f.attr, None)),
            "scope": f.scope,  # ADR 0047: "agent" | "host"
            "source": "approval_baseline" if f.key in baseline_keys else _source_for(f.key, agent_doc, host_doc),
            "placeholder": f.placeholder,
            # Lets the console refresh a model-backed dropdown from a DIFFERENT gateway than the
            # saved one (#1386): a "Get models" action probes the form's api_base/key and merges
            # the result into every field whose options come from "models".
            "options_source": f.options_source,
        }
        if f.type == "model_chain":
            from graph.config import _as_chain

            entry.update(role=f.role, subhead=f.subhead, inherits=f.inherits)
            if f.role == "main":
                entry["legacy_fallbacks"] = _as_chain(config.routing_fallback_models)
            entry["value"] = _as_chain(current)
            entry["default"] = _as_chain(getattr(defaults, f.attr, None))
        elif f.type == "secret":
            entry["value"] = ""
            entry["is_set"] = bool(current)
        else:
            entry["value"] = _jsonable(current)
        if f.minimum is not None:
            entry["minimum"] = f.minimum
        if f.maximum is not None:
            entry["maximum"] = f.maximum
        if f.option_labels:
            entry["option_labels"] = dict(f.option_labels)  # select: value → visible text
        if f.info:
            entry["info"] = f.info  # technical detail behind the console's Info button
        if f.depends_on:
            entry["depends_on"] = f.depends_on  # #963 — full dotted sibling key
        if is_credential_plane_key(f.key):
            entry["credential_plane"] = True  # ADR 0121 D4 — refused to device-scope callers
        # The value this agent would fall back to (#5812): the machine's, when the Host
        # layer sets the key — so an agent that sets its own can say what it differs from.
        # Never for a secret, which is never echoed.
        if f.type != "secret":
            found, host_value = _value_at(host_doc, f.key)
            if found:
                entry["host_value"] = (
                    _as_chain(host_value) if f.type == "model_chain" else _jsonable(host_value)
                )
        if set_by_agents and f.scope == "host" and set_by_agents.get(f.key):
            entry["set_by_agents"] = list(set_by_agents[f.key])
        groups.setdefault(f.section, {"section": f.section, "fields": []})["fields"].append(entry)

    # Plugin-declared settings fields (ADR 0019) — value from config.plugin_config,
    # rendered + saved through the same generic Settings surface (key = dotted
    # YAML path, so apply_updates_to_yaml + secret routing handle it for free).
    plugin_cfg = getattr(config, "plugin_config", {}) or {}
    # Plugin-level actions belong on ONE visible group even when tab metadata splits
    # one authored display group into several schema groups. Repeating Test/Guide on
    # every tab is misleading, and a per-tab Test payload silently omits sibling-tab
    # credentials that the endpoint previously received together.
    plugin_actions: dict[str, dict] = {}
    for sch, full_key, key, spec in _plugin_field_specs():
        if is_hidden_setting(full_key, hidden):
            continue  # settings.hidden (#2172) covers plugin-declared fields/groups too
        section_cfg = plugin_cfg.get(sch.section) or sch.defaults
        current = section_cfg.get(key)
        ftype = spec.get("type", "string")
        group = _plugin_group(sch, spec)
        tab_id = str(spec.get("tab") or "")
        tabs = list(getattr(sch, "settings_tabs", []) or [])
        tab_index = next((i for i, tab in enumerate(tabs) if tab.get("id") == tab_id), None)
        tab = tabs[tab_index] if tab_index is not None else None
        entry = {
            "key": full_key,
            "label": spec.get("label", key),
            "type": ftype,
            # A plugin can declare `type: path` too and gets the same Browse… picker —
            # plugins hold as many local paths as the core does (vaults, repos, export
            # dirs), and none of them should be a free-text box either.
            "path_kind": "file" if spec.get("path_kind") == "file" else "dir",
            # `multiple: true` on a plugin `path` setting → the list-of-paths control. An
            # older core never emits this key, so the console falls back to the single box
            # — the stored "\n"-joined string reads fine either way.
            "multiple": ftype == "path" and spec.get("multiple") is True,
            "section": group,
            "description": spec.get("description", ""),
            "restart": bool(spec.get("restart", False)),
            "options": list(spec.get("options", []) or []),
            "default": _jsonable(sch.defaults.get(key)),
            "scope": "agent",  # plugin config is agent-local (ADR 0047 D6)
            "source": "agent" if current is not None else "default",
        }
        if ftype == "secret":
            entry["value"] = ""
            entry["is_set"] = bool(current)
        else:
            entry["value"] = _jsonable(current)
        if spec.get("info"):
            entry["info"] = str(spec["info"])  # technical detail behind the Info button
        if spec.get("minimum") is not None:
            entry["minimum"] = spec["minimum"]
        if spec.get("maximum") is not None:
            entry["maximum"] = spec["maximum"]
        # #963 — a plugin spec uses the SHORT sibling key (e.g. depends_on.key
        # "ask_enabled"); resolve it to the full dotted path the UI sees so the
        # console can match it against the rendered sibling field.
        dep = spec.get("depends_on")
        if isinstance(dep, dict) and dep.get("key"):
            dk = str(dep["key"])
            if not dk.startswith(f"{sch.section}."):
                dk = f"{sch.section}.{dk}"
            entry["depends_on"] = {**dep, "key": dk}
        # `plugin_id` tags the group with its owning plugin so the console can fold
        # the config into that plugin's row in the Plugins surface (ADR 0059, bd-23a.3).
        # One display group may contribute fields to several Configure tabs. Keep
        # those as distinct schema groups while preserving the authored section
        # label; the NUL-delimited key is internal and never leaves this function.
        plugin_id = getattr(sch, "plugin_id", None)
        group_key = f"plugin:{plugin_id}\0{group}\0{tab_id}"
        groups.setdefault(group_key, {"section": group, "fields": [], "plugin_id": plugin_id})["fields"].append(entry)
        if tab is not None:
            groups[group_key]["settings_tab"] = {
                "id": tab["id"],
                "label": tab["label"],
                "order": tab_index,
            }
        if plugin_id is not None:
            actions = plugin_actions.setdefault(plugin_id, {})
            if getattr(sch, "test", False):
                actions["test"] = {"endpoint": f"/api/config/test-{sch.section}"}
            if getattr(sch, "guide_url", ""):
                actions["guide_url"] = sch.guide_url

    # Put each plugin-level action on the first DISPLAYED tab: Configuration when
    # unassigned fields exist, otherwise the lowest manifest tab order. The schema
    # field order may interleave tabs and must not decide where the one action lands.
    out = list(groups.values())
    group_pos = {id(group): index for index, group in enumerate(out)}
    for plugin_id, actions in plugin_actions.items():
        candidates = [group for group in out if group.get("plugin_id") == plugin_id]
        if not candidates:
            continue
        target = min(
            candidates,
            key=lambda group: (
                0 if not group.get("settings_tab") else 1 + int(group["settings_tab"]["order"]),
                group_pos[id(group)],
            ),
        )
        target.update(actions)

    # Insertion order = first appearance in FIELDS (core), then plugins.
    # Position by the group object, not its display section: plugin groups may
    # intentionally reuse a generic label across tabs/plugins. Keying this map by
    # the label made the last duplicate steal the first one's position.
    group_pos = {id(g): i for i, g in enumerate(out)}
    for g in out:
        # A plugin's authored group label is presentation, not a core section id.
        # Generic names such as "Runtime" must remain under Plugins instead of
        # accidentally inheriting the core Runtime → Box category mapping.
        g["category"] = "Plugins" if g.get("plugin_id") else _category_for(g["section"])

    def _sort_key(g: dict) -> tuple[int, int]:
        cat = g["category"]
        cat_rank = _CATEGORY_ORDER.index(cat) if cat in _CATEGORY_ORDER else len(_CATEGORY_ORDER)
        return (cat_rank, group_pos[id(g)])

    out.sort(key=_sort_key)
    return out


def validate_flat(updates: dict[str, Any], hidden: list[str] | None = None) -> tuple[bool, str | None]:
    """Light per-field validation against the registry before persisting.

    ``hidden`` is the live ``settings.hidden`` list (#2172): a hidden key is refused
    outright — the schema never rendered it, so any write to it is either a stale
    client or an attempt to change a setup-time-locked value through the UI.
    """
    plugin_keys = {full: spec for _, full, _, spec in _plugin_field_specs()}
    for key, val in updates.items():
        if is_hidden_setting(key, hidden):
            return False, f"{key} is locked by settings.hidden"
        f = _BY_KEY.get(key)
        if f is None:
            spec = plugin_keys.get(key)
            if spec is None:
                return False, f"unknown setting: {key}"
            t = spec.get("type", "string")
            if t == "bool" and not isinstance(val, bool):
                return False, f"{key} must be a boolean"
            if t == "number" and (not isinstance(val, (int, float)) or isinstance(val, bool)):
                return False, f"{key} must be a number"
            # Same guard the core `path` fields get below — a plugin path field is fed by
            # the same picker, so the same "client sent the whole entry object" mistake
            # must fail here rather than write a dict into the plugin's config.
            if t == "path" and not isinstance(val, str):
                return False, f"{key} must be a string path"
            continue
        if f.type == "bool" and not isinstance(val, bool):
            return False, f"{key} must be a boolean"
        if f.type == "number":
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return False, f"{key} must be a number"
            if f.minimum is not None and val < f.minimum:
                return False, f"{key} must be ≥ {f.minimum}"
            if f.maximum is not None and val > f.maximum:
                return False, f"{key} must be ≤ {f.maximum}"
            if key == "model.turn_stall_timeout_seconds" and 0 < val < MIN_STALL_TIMEOUT_S:
                return False, (
                    f"{key} must be 0 (off) or at least {MIN_STALL_TIMEOUT_S:g}s — /workflow and "
                    f"/<subagent> runs report progress every {PROGRESS_MIN_INTERVAL_S:g}s, so a "
                    "shorter window would stop them mid-work"
                )
        if f.type in {"string_list", "model_chain"}:
            # A model-role chain (ADR 0133) accepts a SCALAR (a chain of one) or a list; a
            # genuine list field accepts only a list. Either way every entry must be a string.
            if key in MODEL_ROLE_CHAIN_KEYS and isinstance(val, str):
                pass
            elif not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
                suffix = " (or a single model string)" if key in MODEL_ROLE_CHAIN_KEYS else ""
                return False, f"{key} must be a list of strings{suffix}"
            # Preserve the select membership guard for model roles that declare a
            # closed option set. Dynamic slot_models remain suggestions, as before.
            if key in MODEL_ROLE_CHAIN_KEYS and f.options:
                entries = [val] if isinstance(val, str) else val
                if any(entry not in f.options for entry in entries):
                    return False, f"{key} entries must be one of {f.options}"
        if f.type == "select" and f.options and val not in f.options:
            return False, f"{key} must be one of {f.options}"
        # `path` saves a plain string like `string` does — the picker is a rendering
        # affordance, not a new value shape. Pin the type anyway so a client that sends
        # the picker's whole entry object ({name, path, kind}) fails loudly here instead
        # of writing a dict into the YAML.
        if f.type == "path" and not isinstance(val, str):
            return False, f"{key} must be a string path"
        if key == "network.public_console_url":
            from security.public_console import normalize_public_console_url

            try:
                normalize_public_console_url(val)
            except ValueError as exc:
                return False, str(exc)
        if key == "network.public_url":
            from graph.config import _public_url

            try:
                _public_url(val)
            except ValueError as exc:
                return False, str(exc)
    return True, None


def nest_updates(updates: dict[str, Any]) -> dict[str, Any]:
    """Turn a flat ``{"model.temperature": 0.5}`` payload into the nested dict
    the YAML writer expects, dropping unset secrets (empty string)."""
    nested: dict[str, Any] = {}
    for key, val in updates.items():
        if key in _SECRET_KEYS and (val is None or val == ""):
            continue  # leave an existing secret untouched
        if key in MODEL_ROLE_CHAIN_KEYS and key != "model.name" and val == []:
            val = ""  # clearing a role restores inheritance
        cursor = nested
        parts = key.split(".")
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = val
    return nested


def restart_keys(updates: dict[str, Any]) -> list[str]:
    """Keys in the payload that need a process restart to take effect."""
    plugin_specs = {full: spec for _, full, _, spec in _plugin_field_specs()}
    return [
        k for k in updates if (_BY_KEY[k].restart if k in _BY_KEY else plugin_specs.get(k, {}).get("restart", False))
    ]


def _jsonable(val: Any) -> Any:
    """Plain, JSON-serializable form of a config value for the schema.

    Lists/tuples become lists; a dataclass instance (e.g. a ``GenerationProfile``
    under ``model.profiles``) becomes a plain dict with its None fields dropped,
    recursing through dicts and lists. ``config explain --json`` builds the schema
    with ``include_hidden=True`` and then ``json.dumps`` it, so even a ui_hidden,
    dataclass-valued field has to come out plain here — otherwise the dump raises
    ``TypeError: Object of type GenerationProfile is not JSON serializable``.
    Everything else passes through unchanged.
    """
    if is_dataclass(val) and not isinstance(val, type):
        return {k: _jsonable(v) for k, v in asdict(val).items() if v is not None}
    if isinstance(val, dict):
        return {k: _jsonable(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_jsonable(v) for v in val]
    return val
