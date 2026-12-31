"""Tests for the settings schema layer (graph/settings_schema.py)."""

from __future__ import annotations

import sys

import pytest

from graph.config import LangGraphConfig
from graph.settings_schema import (
    _AUTOSTART_INFO,
    FIELDS,
    build_schema,
    nest_updates,
    restart_keys,
    validate_flat,
)


@pytest.mark.parametrize("value, valid", [
    ("known", True), (["known", "backup"], True), ([], True),
    ("typo", False), (["known", "typo"], False), (["known", 1], False),
])
def test_model_chain_preserves_declared_option_validation(monkeypatch, value, valid):
    model = next(f for f in FIELDS if f.key == "model.name" and not f.ui_hidden)
    monkeypatch.setattr(model, "options", ["known", "backup"])
    assert validate_flat({"model.name": value})[0] is valid


def test_dynamic_model_options_remain_open_to_custom_ids():
    # The old select guard only enforced Field.options, which is empty for
    # model.name. Probed slot_models are suggestions, not a closed catalog.
    assert validate_flat({"model.name": "custom:model"}) == (True, None)
    assert validate_flat({"model.name": ["custom:model", "gateway:fallback"]}) == (True, None)


def test_schema_groups_and_values():
    cfg = LangGraphConfig()
    groups = build_schema(cfg, model_options=["a", "b"])
    # Grouped + ordered by domain (ADR 0048): Identity leads, then the Model domain — now
    # "Model & runtime" (agent_runtime folded in from Behavior, ADR 0033 D1 amended) /
    # Favorite models / Caching; role chains have their own group.
    assert [g["section"] for g in groups][:4] == ["Identity", "Model & runtime", "Favorite models", "Caching"]
    # The ACP runtime selector is DEPRECATED (2026-08-11) — ui_hidden, so the model
    # section leads with generation settings; agent_runtime stays in FIELDS for legacy
    # config round-trip only (delegates keep ACP; the brain doesn't).
    model_runtime = next(g for g in groups if g["section"] == "Model & runtime")
    assert [f["key"] for f in model_runtime["fields"]][:1] == ["model.temperature"]
    assert model_runtime["category"] == "Model"
    fields = [f for g in groups for f in g["fields"]]
    # Every core FIELD is present — EXCEPT ui_hidden ones, which stay in FIELDS for
    # config round-trip but aren't rendered in the settings UI (e.g. identity.name,
    # owned by the dedicated Identity panel — #1076). (build_schema also appends
    # plugin-declared settings — e.g. discord — so count only the core-keyed fields,
    # which keeps this robust to whichever plugins are installed.)
    core_keys = {f.key for f in FIELDS}
    visible_core = [f for f in FIELDS if not f.ui_hidden]
    assert len([f for f in fields if f["key"] in core_keys]) == len(visible_core)
    assert "identity.name" not in {f["key"] for f in fields}  # ui_hidden → not in the UI
    for f in fields:
        assert {"key", "label", "type", "value", "default", "restart", "description"} <= set(f)
    # The lead model is now an ordered-chain editor (ADR 0133) — model_chain, like the
    # other model-role slots — carrying the probed options as suggestions.
    model = next(f for f in fields if f["key"] == "model.name")
    assert model["type"] == "model_chain" and model["options"] == ["a", "b"]
    # The free-text model fields ALSO carry the gateway list (as datalist
    # suggestions) — they stay `string` (blank/any alias allowed), not `select`.
    transcribe = next(f for f in fields if f["key"] == "knowledge.transcribe_model")
    assert transcribe["type"] == "string" and transcribe["options"] == ["a", "b"]
    # The auxiliary-slot fields are ordered-chain editors now (ADR 0133 D1) — a scalar or a
    # list, so a typed legacy acp:<agent> / single alias still validates (MODEL_ROLE_CHAIN_KEYS).
    for key in ("routing.aux_model", "compaction.model", "goal.eval_model"):
        f = next(f for f in fields if f["key"] == key)
        assert f["type"] == "model_chain" and f["options"] == ["a", "b"]
    # The legacy fallback list remains writable but is hidden from the form.
    assert "routing.fallback_models" not in {f["key"] for f in fields}
    # The /model favorites (#1957) — same ordered combobox-list treatment, models-backed.
    favorites = next(f for f in fields if f["key"] == "model.favorites")
    assert favorites["type"] == "string_list" and favorites["options"] == ["a", "b"]
    assert favorites["default"] == [] and favorites["scope"] == "agent"
    # #1386 — every CORE entry carries options_source so the console knows which dropdowns to
    # refresh from a freshly-probed gateway ("Get models"). Model-backed → "models"/"models+acp".
    assert all("options_source" in f for f in fields if f["key"] in core_keys)
    # ADR 0106: the lead model names its connection like any other slot.
    assert model["options_source"] == "slot_models"
    # ACP aliases are no longer OFFERED in the aux/compaction/eval dropdowns
    # (deprecated with the runtime) — typed legacy values still validate (string).
    # Every model slot speaks CROSS-PROVIDER `<provider>:<model>` options now — including
    # model.name, since ADR 0106 removed the single lead provider it used to belong to.
    assert next(f for f in fields if f["key"] == "routing.aux_model")["options_source"] == "slot_models"
    # The runtime select is deprecated: never rendered, but still a known key so a
    # legacy `agent_runtime: acp:*` round-trips and the wizard's explicit
    # `agent_runtime: "native"` write (the escape hatch) still validates.
    assert all(f["key"] != "agent_runtime" for f in fields)
    from graph.settings_schema import is_known_key

    assert is_known_key("agent_runtime")
    assert next(f for f in FIELDS if f.key == "agent_runtime").ui_hidden is True


def test_inflight_limiter_fields_surfaced_in_model_runtime():
    """ADR 0115 D2 (#3760): the three limiter knobs render in Settings ▸ Model & runtime,
    agent-scoped, hot-reloaded, minimum=0, with descriptions stating the per-process scope
    and that the queue bound is separate from `request_timeout`."""
    groups = build_schema(LangGraphConfig())
    by_key = {f["key"]: f for g in groups for f in g["fields"]}

    for key, attr in (
        ("model.max_inflight", "llm_max_inflight"),
        ("model.inflight_queue_timeout", "llm_inflight_queue_timeout"),
        ("model.inflight_interactive_reserve", "llm_inflight_interactive_reserve"),
    ):
        f = by_key.get(key)
        assert f is not None, f"{key} must render in the settings UI"
        assert f["type"] == "number"
        assert f["section"] == "Model & runtime"
        assert f["scope"] == "agent"  # per-process budget, NOT box-wide (ADR 0115 D2)
        assert f["restart"] is False  # hot-reloadable
        schema_field = next(sf for sf in FIELDS if sf.key == key)
        assert schema_field.attr == attr
        assert schema_field.minimum == 0

    # Defaults mirror the dataclass (off / 300 s / 1 reserved).
    assert by_key["model.max_inflight"]["default"] == 0
    assert by_key["model.inflight_queue_timeout"]["default"] == 300.0
    assert by_key["model.inflight_interactive_reserve"]["default"] == 1

    # The descriptions carry the two contract points the ADR requires operators to see.
    assert "in this agent's process" in by_key["model.max_inflight"]["description"]
    assert "request_timeout" in by_key["model.inflight_queue_timeout"]["info"]

    # 0 is a valid value on each (limiter off / no wait / no reserve); negatives are not.
    assert validate_flat({"model.max_inflight": 0})[0] is True
    assert validate_flat({"model.max_inflight": -1})[0] is False
    assert validate_flat({"model.inflight_queue_timeout": 0})[0] is True
    assert validate_flat({"model.inflight_interactive_reserve": -1})[0] is False


def test_fleet_autostart_row_toggle_schema_contract():
    """The Fleet rows resolve this exact host-scoped list from /api/settings/schema."""
    fields = {
        field["key"]: field for group in build_schema(LangGraphConfig(), model_options=[]) for field in group["fields"]
    }
    autostart = fields["fleet.autostart"]
    assert autostart["type"] == "string_list"
    assert autostart["scope"] == "host"
    assert autostart["value"] == []


def test_acp_runtime_deprecated_hidden_from_selects_but_still_validates():
    """ACP-as-runtime is DEPRECATED (2026-08-11; delegates keep ACP): custom ACP
    agents no longer surface in ANY selection UI — no runtime select is rendered,
    and the aux dropdown offers gateway models only. Legacy values still VALIDATE
    (round-trip + the wizard's explicit native write must keep working)."""
    cfg = LangGraphConfig()
    cfg.acp_agents = {"myagent": {"command": "my-acp", "args": ["--acp"], "label": "My Agent"}}
    fields = {f["key"]: f for g in build_schema(cfg, model_options=["a"]) for f in g["fields"]}

    assert "agent_runtime" not in fields  # deprecated: never rendered, even with custom agents
    assert fields["routing.aux_model"]["options"] == ["a"]  # acp aliases no longer offered

    # Legacy values still validate — deprecation must not strand an existing config.
    assert validate_flat({"agent_runtime": "acp:myagent"})[0] is True
    assert validate_flat({"agent_runtime": "native"})[0] is True


def test_groups_carry_category_in_taxonomy_order():
    """ADR 0048: every group is tagged with a domain category, and categories appear
    contiguously in _CATEGORY_ORDER (so the console sub-nav is stable)."""
    from graph.settings_schema import _CATEGORY_ORDER

    groups = build_schema(LangGraphConfig())
    cats = [g["category"] for g in groups]
    assert all(cats), "every group must carry a category"
    assert cats[0] == "Identity"
    # First-appearance order of categories matches _CATEGORY_ORDER (contiguous).
    seen: list[str] = []
    for c in cats:
        if c not in seen:
            seen.append(c)
    assert seen == [c for c in _CATEGORY_ORDER if c in seen]
    # Known domain mappings hold (ADR 0048).
    by_section = {g["section"]: g["category"] for g in groups}
    assert by_section["Middleware"] == "Behavior"
    assert by_section["Model & runtime"] == "Model"
    assert "Agent runtime" not in by_section  # folded into "Model & runtime" (ADR 0033 D1 amended)
    assert by_section["Telemetry"] == "Box"
    # Knowledge is split into Recall/Ingestion/History, all under the Knowledge domain.
    assert by_section["Recall"] == "Knowledge"
    assert by_section["Ingestion"] == "Knowledge"
    assert by_section["History"] == "Knowledge"
    assert "Knowledge" not in by_section  # the single 22-field wall is gone


def test_egress_allowlist_surfaced_in_box_network():
    """The egress allowlist (ADR 0008) is editable in Settings ▸ Box ▸ Network —
    a host-scoped, hot-reloaded string_list (so it renders in the generic list editor)."""
    groups = build_schema(LangGraphConfig())
    by_key = {f["key"]: f for g in groups for f in g["fields"]}
    e = by_key.get("egress.allowed_hosts")
    assert e is not None, "egress.allowed_hosts must be rendered in the settings UI"
    assert e["type"] == "string_list"
    assert e["section"] == "Network"
    assert e["scope"] == "host"  # box-wide default (ADR 0047)
    assert e["restart"] is False  # set_allowed_hosts runs on live-reload
    assert e["default"] == []
    section_cat = {g["section"]: g["category"] for g in groups}
    assert section_cat["Network"] == "Box"
    assert section_cat["Runtime"] == "Box"


def test_knowledge_split_into_subsections():
    """The Knowledge domain renders as Recall → Ingestion → History (not one wall)."""
    groups = build_schema(LangGraphConfig())
    kn = [g["section"] for g in groups if g["category"] == "Knowledge"]
    assert kn == ["Recall", "Ingestion", "History"]
    keys = {g["section"]: [f["key"] for f in g["fields"]] for g in groups if g["category"] == "Knowledge"}
    assert "knowledge.top_k" in keys["Recall"]
    assert "knowledge.transcribe_model" in keys["Ingestion"]
    assert "checkpoint.db_path" in keys["History"]


def test_secrets_are_redacted_with_is_set():
    cfg = LangGraphConfig()
    cfg.auth_token = "super-secret"
    fields = {f["key"]: f for g in build_schema(cfg) for f in g["fields"]}
    tok = fields["auth.token"]
    assert tok["type"] == "secret" and tok["value"] == "" and tok["is_set"] is True
    # model.api_key is no longer RENDERED (Connections owns keys, ADR 0106) — the
    # redaction contract above is asserted on auth.token, which still is. That the
    # retired key still round-trips redacted is covered by the config_to_dict golden.
    assert "model.api_key" not in fields


def test_current_values_reflect_config():
    cfg = LangGraphConfig()
    cfg.compaction_enabled = True
    cfg.aux_model = "protolabs/fast"
    fields = {f["key"]: f for g in build_schema(cfg) for f in g["fields"]}
    assert fields["compaction.enabled"]["value"] is True
    assert fields["routing.aux_model"]["value"] == ["protolabs/fast"]


def test_validate_rejects_bad_types_and_bounds():
    assert validate_flat({"compaction.enabled": "yes"})[0] is False  # not bool
    assert validate_flat({"model.temperature": 5})[0] is False  # > max 2
    assert validate_flat({"model.max_iterations": 0})[0] is False  # < min 1
    assert validate_flat({"routing.fallback_models": "x"})[0] is False  # not list
    assert validate_flat({"prompt_cache.ttl": "9m"})[0] is False  # not in options
    assert validate_flat({"nope.nope": 1})[0] is False  # unknown key
    assert validate_flat({"model.temperature": 0.5, "compaction.enabled": True})[0] is True
    # skills.top_k allows 0 ("index off, /slash + load_skill still work" — ADR 0060),
    # so the schema agrees with the runtime that honors 0; negatives still rejected.
    assert validate_flat({"skills.top_k": 0})[0] is True
    assert validate_flat({"skills.top_k": -1})[0] is False


def test_nest_updates_builds_yaml_shape_and_drops_blank_secrets():
    nested = nest_updates(
        {
            "model.temperature": 0.5,
            "prompt_cache.warm.enabled": True,  # 3-level
            "auth.token": "",  # blank secret → dropped (leave existing)
            "model.api_key": "sk-new",  # set secret → kept
        }
    )
    assert nested == {
        "model": {"temperature": 0.5, "api_key": "sk-new"},
        "prompt_cache": {"warm": {"enabled": True}},
    }


def test_restart_keys_flags_only_restart_fields():
    keys = restart_keys({"runtime.autostart_on_boot": True, "model.temperature": 0.5})
    assert keys == ["runtime.autostart_on_boot"]


# ── #964 text type + #963 depends_on ──────────────────────────────────────────


def _fake_plugin_specs(monkeypatch, specs: list[dict]):
    """Install fake plugin-declared settings specs (ADR 0019) so build_schema /
    validate_flat see them as a plugin's `settings:`. Returns nothing — the schema
    is read through the monkeypatched `_plugin_field_specs`."""
    from types import SimpleNamespace

    sch = SimpleNamespace(
        section="artifact",
        defaults={s["key"]: s.get("default") for s in specs},
        test=False,
    )
    tuples = [(sch, f"artifact.{s['key']}", s["key"], s) for s in specs]
    monkeypatch.setattr("graph.settings_schema._plugin_field_specs", lambda: tuples)


def test_text_field_renders_as_text_and_validates_like_string(monkeypatch):
    """#964 — a scalar `text` field surfaces its type verbatim and validates like a
    plain string (a multiline value is fine; no list/number coercion)."""
    _fake_plugin_specs(
        monkeypatch,
        [
            {"key": "ask_system", "label": "Ask system", "type": "text", "default": ""},
        ],
    )
    fields = {f["key"]: f for g in build_schema(LangGraphConfig()) for f in g["fields"]}
    assert fields["artifact.ask_system"]["type"] == "text"
    assert validate_flat({"artifact.ask_system": "line 1\nline 2"})[0] is True


def test_depends_on_resolves_plugin_short_key_to_full_key(monkeypatch):
    """#963 — a plugin spec's `depends_on.key` is a SHORT sibling key; build_schema
    resolves it to the full dotted path the console matches against."""
    _fake_plugin_specs(
        monkeypatch,
        [
            {"key": "ask_enabled", "label": "Interactive", "type": "bool", "default": False},
            {
                "key": "ask_system",
                "label": "Ask system",
                "type": "text",
                "depends_on": {"key": "ask_enabled", "equals": True},
            },
        ],
    )
    fields = {f["key"]: f for g in build_schema(LangGraphConfig()) for f in g["fields"]}
    assert fields["artifact.ask_system"]["depends_on"] == {"key": "artifact.ask_enabled", "equals": True}
    # An already-qualified key is left as-is (no double prefix).
    _fake_plugin_specs(
        monkeypatch,
        [
            {"key": "x", "label": "X", "type": "text", "depends_on": {"key": "artifact.ask_enabled", "equals": True}},
        ],
    )
    fields = {f["key"]: f for g in build_schema(LangGraphConfig()) for f in g["fields"]}
    assert fields["artifact.x"]["depends_on"]["key"] == "artifact.ask_enabled"


def test_core_field_depends_on_passed_through(monkeypatch):
    """#963 — a core Field's `depends_on` (full dotted key) flows through unchanged."""
    from graph.settings_schema import Field

    demo = Field(
        "demo.child",
        "compaction_keep_messages",
        "Child",
        "number",
        "Demo",
        depends_on={"key": "compaction.enabled", "equals": True},
    )
    monkeypatch.setattr("graph.settings_schema.FIELDS", [demo])
    groups = build_schema(LangGraphConfig())
    entry = next(e for g in groups for e in g["fields"] if e["key"] == "demo.child")
    assert entry["depends_on"] == {"key": "compaction.enabled", "equals": True}


def test_filesystem_and_tools_sections_surfaced_under_capabilities():
    """run_command is fully disableable from Settings (per agent): the filesystem
    knobs (ADR 0007) + the tools.disabled denylist render under Capabilities, all
    hot-reload (a save rebuilds the graph), all agent-scoped (leaf overridable)."""
    groups = build_schema(LangGraphConfig())
    by_key = {f["key"]: f for g in groups for f in g["fields"]}
    section_cat = {g["section"]: g["category"] for g in groups}
    assert section_cat["Filesystem"] == "Capabilities"
    assert section_cat["Tools"] == "Capabilities"

    for key, default in (
        ("filesystem.enabled", True),
        ("filesystem.allow_run", True),
        ("filesystem.run_requires_approval", True),
        ("filesystem.write_requires_approval", False),
        ("filesystem.delete_requires_approval", True),
        ("filesystem.bypass_allowed", True),
    ):
        f = by_key[key]
        assert f["type"] == "bool" and f["section"] == "Filesystem"
        assert f["restart"] is False  # a settings save rebuilds the graph
        assert f["scope"] == "agent"  # per-agent kill switch, not box-wide
        assert f["default"] is default

    # The gates cascade in the UI: allow_run hides under enabled, approval under
    # allow_run, bypass under approval (truthy depends_on, #963).
    assert by_key["filesystem.allow_run"]["depends_on"] == {"key": "filesystem.enabled"}
    assert by_key["filesystem.run_requires_approval"]["depends_on"] == {"key": "filesystem.allow_run"}
    assert by_key["filesystem.write_requires_approval"]["depends_on"] == {"key": "filesystem.enabled"}
    assert by_key["filesystem.bypass_allowed"]["depends_on"] == {"key": "filesystem.run_requires_approval"}

    dis = by_key["tools.disabled"]
    assert dis["type"] == "string_list" and dis["section"] == "Tools"
    assert dis["default"] == [] and dis["restart"] is False

    fleet_diag = by_key["tools.fleet_diagnostics.enabled"]
    assert fleet_diag["type"] == "bool" and fleet_diag["section"] == "Tools"
    assert fleet_diag["default"] is False and fleet_diag["restart"] is False


def test_every_core_section_is_mapped_to_a_category():
    """No core section may fall through to the "Plugins" default (D5).

    `_category_for` defaults an unmapped section to "Plugins" (the Integrations surface) —
    correct for genuinely plugin-contributed sections, but a trap for CORE ones: `Media` and
    `Persona` silently filed themselves under Integrations for exactly this reason. This pins
    the contract: every section declared by a core FIELD must have an explicit
    `_SECTION_CATEGORY` entry, so a new core section can't strand itself by accident.
    """
    from graph.settings_schema import FIELDS, _SECTION_CATEGORY

    core_sections = {f.section for f in FIELDS}
    unmapped = sorted(core_sections - set(_SECTION_CATEGORY))
    assert not unmapped, (
        f"core section(s) {unmapped} have no _SECTION_CATEGORY entry and would default to "
        f"'Plugins' (Integrations). Map each to its real category."
    )


def test_persona_and_media_are_not_swept_into_plugins():
    """Regression for D5: the two core sections that used to hit the default."""
    from graph.settings_schema import _category_for

    assert _category_for("Persona") == "Identity"  # SOUL/self-edit belongs with Identity
    assert _category_for("Media") == "Plugins"  # interim (no Capabilities panel yet) — but EXPLICIT
    # A genuinely unknown (plugin) section still gets the Integrations default.
    assert _category_for("Discord") == "Plugins"


# ── `multiple: true` on a `path` field — the list-of-folders control ──────────


def test_core_path_field_emits_multiple(monkeypatch):
    """A core `path` Field with `multiple=True` emits `multiple: true` so the console
    renders one row per folder; every other field emits `false` (the key is always
    present, like `path_kind`, so the client never needs a type check)."""
    from graph.settings_schema import Field

    many = Field("demo.dirs", "project_dir", "Dirs", "path", "Demo", multiple=True)
    one = Field("demo.dir", "project_dir", "Dir", "path", "Demo")
    # `multiple` is a path-only hint — a stray flag on another type is not emitted as true.
    stray = Field("demo.name", "project_dir", "Name", "string", "Demo", multiple=True)
    monkeypatch.setattr("graph.settings_schema.FIELDS", [many, one, stray])
    entries = {e["key"]: e for g in build_schema(LangGraphConfig()) for e in g["fields"]}
    assert entries["demo.dirs"]["multiple"] is True
    assert entries["demo.dir"]["multiple"] is False
    assert entries["demo.name"]["multiple"] is False


def test_plugin_path_setting_emits_multiple_and_saves_a_newline_joined_string(monkeypatch):
    """A plugin manifest `path` setting with `multiple: true` emits it (only a literal
    true counts, and only on `path`); the stored value stays ONE string — the rows joined
    with "\\n" — and validation still accepts exactly that, refusing a raw list."""
    _fake_plugin_specs(
        monkeypatch,
        [
            {"key": "data_dirs", "label": "Data folders", "type": "path", "path_kind": "dir", "multiple": True},
            {"key": "one_dir", "label": "One", "type": "path"},
            {"key": "truthy", "label": "Truthy", "type": "path", "multiple": "yes"},
            {"key": "label", "label": "Label", "type": "string", "multiple": True},
        ],
    )
    fields = {f["key"]: f for g in build_schema(LangGraphConfig()) for f in g["fields"]}
    assert fields["artifact.data_dirs"]["multiple"] is True
    assert fields["artifact.data_dirs"]["path_kind"] == "dir"
    assert fields["artifact.one_dir"]["multiple"] is False
    assert fields["artifact.truthy"]["multiple"] is False
    assert fields["artifact.label"]["multiple"] is False
    assert validate_flat({"artifact.data_dirs": "/srv/a\n/srv/b"}) == (True, None)
    ok, msg = validate_flat({"artifact.data_dirs": ["/srv/a", "/srv/b"]})
    assert ok is False and "string path" in (msg or "")


def test_restart_keys_includes_plugin_fields(monkeypatch):
    _fake_plugin_specs(
        monkeypatch,
        [
            {"key": "workers", "type": "number", "restart": True},
            {"key": "title", "type": "string", "restart": False},
        ],
    )
    from graph.settings_schema import _plugin_field_specs

    keys = {key.rsplit(".", 1)[1]: key for _, key, _, _ in _plugin_field_specs()}
    assert restart_keys(
        {
            keys["workers"]: 4,
            keys["title"]: "new",
            "runtime.autostart_on_boot": True,
            "unknown.field": True,
        }
    ) == [keys["workers"], "runtime.autostart_on_boot"]


def test_knowledge_help_names_memory_and_document_tools():
    """Settings distinguish durable memory from imported document search. Since
    readability 3c the tool names live in the Info text, not the visible description."""
    groups = build_schema(LangGraphConfig())
    fields = {f["key"]: f for g in groups for f in g["fields"]}
    for key in ("knowledge.inject_namespaces", "knowledge.inject_min_trust"):
        description, info = fields[key]["description"], fields[key]["info"]
        assert "memories" in description and "documents" in description
        assert "memory_search and knowledge_search" in info
        assert "_search" not in description
        assert "memory_recall" not in description + info
    hot_write = fields["knowledge.hot_write_confirm"]
    assert "memory_save" in hot_write["info"] and "knowledge_ingest" in hot_write["info"]
    assert "memory_save" not in hot_write["description"]
    assert "memory_ingest" not in hot_write["description"] + hot_write["info"]


ROLE_FIELDS = [
    ("main", "model.name", "Main and aux", ""),
    ("aux", "routing.aux_model", "Main and aux", "main"),
    ("compaction", "compaction.model", "Memory", "aux"),
    ("harvest", "memory.harvest_model", "Memory", "aux"),
    ("facts", "memory.facts_model", "Memory", "harvest"),
    ("memory_select", "memory.select_model", "Memory", "aux"),
    ("memory_gist", "memory.gist_model", "Memory", "aux"),
    ("goal_eval", "goal.eval_model", "Checks", "aux"),
    ("soul_drift_judge", "soul.drift.judge.model", "Checks", "aux"),
    ("image_describe", "knowledge.image_describe_model", "Media", "main"),
]


def test_model_roles_schema_contract():
    group = next(g for g in build_schema(LangGraphConfig(routing_fallback_models=["legacy:model"])) if g["section"] == "Model roles")
    assert group["fields"][0]["legacy_fallbacks"] == ["legacy:model"]
    assert group["category"] == "Model"
    chains = [f for f in group["fields"] if f["type"] == "model_chain"]
    assert [(f["role"], f["key"], f["subhead"], f["inherits"]) for f in chains] == ROLE_FIELDS
    assert [f["key"] for f in group["fields"] if f["type"] != "model_chain"] == ["subagents"]
    legacy_labels = {"Primary model", "Auxiliary (fast) model", "Fallback models", "Summarizer model",
                     "Verifier model", "Image description model"}
    legacy = [f for f in FIELDS if f.label in legacy_labels]
    assert {f.label for f in legacy} == legacy_labels
    assert all(f.ui_hidden for f in legacy)


@pytest.mark.parametrize("stored, expected", [("one", ["one"]), ("", []), ("  ", []),
                                             ([], []), (["one", "two"], ["one", "two"])])
def test_model_chain_read_write_contract(stored, expected):
    from graph.config_io import config_to_dict

    cfg = LangGraphConfig()
    for role, key, _, _ in ROLE_FIELDS:
        field = next(f for f in FIELDS if f.key == key and f.type == "model_chain")
        setattr(cfg, field.attr, stored)
    fields = {f["key"]: f for g in build_schema(cfg) for f in g["fields"]}
    for role, key, _, _ in ROLE_FIELDS:
        assert fields[key]["value"] == expected
        assert isinstance(fields[key]["default"], list)
        assert validate_flat({key: stored}) == (True, None)
        assert validate_flat({key: [1]})[0] is False
        nested = nest_updates({key: expected})
        value = nested
        for part in key.split("."):
            value = value[part]
        assert value == ("" if role != "main" and expected == [] else expected)
    assert config_to_dict(cfg)["model"]["name"] == stored


@pytest.mark.parametrize("chain", ["one", ["one", "two"]])
def test_subagent_model_chains_keep_dynamic_names(chain):
    from graph.config_io import config_to_dict

    updates = {"subagents.custom_worker.model": chain}
    nested = nest_updates(updates)
    assert nested == {"subagents": {"custom_worker": {"model": chain}}}
    cfg = LangGraphConfig.from_dict(nested)
    assert config_to_dict(cfg)["subagents"]["custom_worker"]["model"] == chain


def test_registry_override_editor_reads_preserves_and_respects_locked_config():
    overrides = {"alpha": {"model": ["one", "two"], "tools": ["example"], "max_turns": 9}}
    cfg = LangGraphConfig(subagent_overrides=overrides)
    fields = {f["key"]: f for g in build_schema(cfg) for f in g["fields"]}
    assert fields["subagents"]["section"] == "Model roles"
    assert fields["subagents"]["value"] == overrides
    assert validate_flat({"subagents": overrides}) == (True, None)
    assert nest_updates({"subagents": overrides}) == {"subagents": overrides}
    cfg.settings_hidden = ["subagents"]
    assert not any(f["key"] == "subagents" for g in build_schema(cfg) for f in g["fields"])
    assert validate_flat({"subagents": overrides}, hidden=cfg.settings_hidden)[0] is False


def test_skills_enable_action_is_writable_and_requires_restart():
    updates = {"skills.enabled": True}
    assert validate_flat(updates) == (True, None)
    assert nest_updates(updates) == {"skills": {"enabled": True}}
    assert restart_keys(updates) == ["skills.enabled"]
    assert validate_flat({"skills.enabled": "true"})[0] is False


def test_mcp_sharing_field_reads_in_plain_words():
    """Settings ▸ MCP's "Sharing" chip renders this field verbatim (label, description and
    option text), so the storage vocabulary must not reach it. The stored values stay
    ``scoped`` / ``layered`` — only what the picker shows is relabelled."""
    import re

    field = next(f for g in build_schema(LangGraphConfig()) for f in g["fields"] if f["key"] == "mcp.scope")
    assert field["options"] == ["scoped", "layered"]
    assert set(field["option_labels"]) == set(field["options"])
    shown = " ".join([field["label"], field["description"], *field["option_labels"].values()])
    assert not re.search(r"\b(commons|box|layered|scoped|stdio)\b", shown, re.I), shown
    assert validate_flat({"mcp.scope": "layered"}) == (True, None)
    # A select without labels keeps the wire shape it always had.
    skills = next(f for g in build_schema(LangGraphConfig()) for f in g["fields"] if f["key"] == "skills.scope")
    assert "option_labels" not in skills


def test_core_field_info_emitted_only_when_set(monkeypatch):
    """Settings readability 1a — a core Field's `info` (technical detail for the
    console's Info button) is emitted only when non-empty; otherwise no key at all."""
    from graph.settings_schema import Field

    with_info = Field(
        "demo.with_info", "compaction_keep_messages", "With info", "number", "Demo",
        description="Plain words.", info="Sets compaction.keep_messages (ADR 0001).",
    )
    without_info = Field("demo.without_info", "compaction_keep_messages", "Without", "number", "Demo")
    monkeypatch.setattr("graph.settings_schema.FIELDS", [with_info, without_info])
    fields = {e["key"]: e for g in build_schema(LangGraphConfig()) for e in g["fields"]}
    assert fields["demo.with_info"]["info"] == "Sets compaction.keep_messages (ADR 0001)."
    assert fields["demo.with_info"]["description"] == "Plain words."
    assert "info" not in fields["demo.without_info"]


def test_plugin_spec_info_emitted_only_when_set(monkeypatch):
    """Settings readability 1a — a plugin spec's `info` is emitted when set; a spec
    without it (or with an empty one) emits no `info` key."""
    _fake_plugin_specs(
        monkeypatch,
        [
            {"key": "with_info", "label": "With", "type": "string", "info": "Stored at artifact.with_info."},
            {"key": "without_info", "label": "Without", "type": "string"},
            {"key": "empty_info", "label": "Empty", "type": "string", "info": ""},
        ],
    )
    fields = {f["key"]: f for g in build_schema(LangGraphConfig()) for f in g["fields"]}
    assert fields["artifact.with_info"]["info"] == "Stored at artifact.with_info."
    assert "info" not in fields["artifact.without_info"]
    assert "info" not in fields["artifact.empty_info"]



@pytest.mark.platform_sensitive
@pytest.mark.parametrize("key, label, description, info", [
    (
        "subagents", "Helper agent overrides",
        "Change selected settings for registered helper agents, including their working and final-response "
        "generation profiles. Other settings stay unchanged.",
        "The override keys include profile and final_profile. See ADR 0128.",
    ),
    (
        "model.turn_stall_timeout_seconds", "Turn stall timeout (s)",
        "Stop a turn after this many seconds without any output, rather than leave chat waiting forever. This "
        "does not limit the total time: a turn that keeps sending output can run as long as needed. Increase "
        "this if a working but silent step stops too soon. Set 0 to turn this off. Otherwise use at least 15 "
        "seconds. Workflows and helper agents report progress every 5 seconds, so a shorter timeout could "
        "stop working tasks. Lower saved values are raised to 15 seconds with a warning.",
        "The saved setting is in config.yaml. Progress comes from /workflow and /<subagent> runs.",
    ),
    (
        "model.round_hard_cap", "Round hard cap",
        "End the turn and report progress after this many model rounds. Set 0, the default, to turn this "
        "limit off. The maximum tool iterations still prevent runaway turns. Goal-driven turns also use Goal "
        "mode → Max rounds per goal turn. If both round limits are set, the smaller applies.",
        "The tool-iteration backstop is model.max_iterations.",
    ),
    (
        "model.empty_retry_lead", "Retry empty lead turns",
        "Give the main agent one extra try, with thinking off, when a turn ends with no tool call and almost "
        "no text because it reached the output limit or used its output for thinking. Every helper agent "
        "already retries this way. The main agent retries only when this is on. Off by default.",
        "",
    ),
    (
        "model.max_inflight", "Max in-flight model calls",
        "Limit simultaneous calls to each model connection in this agent's process. Set 0, the default, for "
        "no limit. This is not a combined limit for this computer. Set each agent's limit so the total stays "
        "within the gateway's capacity.",
        "A lane is a resolved endpoint and model pair. Each process has its own budget.",
    ),
    (
        "model.inflight_queue_timeout", "In-flight queue timeout (s)",
        "How long a model call may wait when all its connection's slots are busy. This is separate from the "
        "request timeout, which starts after a slot becomes available. The wait is kept shorter than the turn "
        "stall timeout, so a queued turn reports a queue error rather than a stall. Applies only when the "
        "simultaneous-call limit is above 0.",
        "The request timeout is request_timeout; the simultaneous-call limit is model.max_inflight.",
    ),
    (
        "model.inflight_interactive_reserve", "Interactive reserved slots",
        "Reserve model-call slots for work you are watching, so background work cannot take the last one. The "
        "reserve cannot exceed the simultaneous-call limit minus one, leaving at least one slot for "
        "background work. Each agent process has its own reserve. Applies only when the limit is on.",
        "The limit is model.max_inflight.",
    ),
    (
        "model_passthrough.allow_remote", "Allow remote callers",
        "Let callers outside this computer use the direct model connection. They still need an access token.",
        "",
    ),
    (
        "prompt_cache.ttl", "Cache lifetime",
        "",
        "",
    ),
    (
        "model.strip_prior_turn_thinking", "Drop earlier turns' thinking",
        "For a Claude subscription: send each request without the thinking from completed earlier turns. "
        "Otherwise, Claude 5.5 models resend, and charge for, every earlier turn's thinking as input. The "
        "current turn keeps its thinking. Earlier turns keep their text and tool calls.",
        "Provider: anthropic-oauth.",
    ),
    (
        "model.favorites", "Favorites",
        "Models offered, in this order, when you switch models in chat with /model, instead of the gateway's "
        "full list. Add, remove and reorder them here. Leave empty to show every gateway model. To pin a "
        "model from another connection, put the connection name first, such as "
        "anthropic-oauth:claude-sonnet-5.",
        "",
    ),
    (
        "model.name", "Main",
        "Models to try in order.",
        "",
    ),
    (
        "routing.aux_model", "Fast model",
        "One model, or a list to try in order. Leave blank to use the main model.",
        "Inherits the main role.",
    ),
    (
        "compaction.model", "Compaction",
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: compaction → aux → main.",
    ),
    (
        "memory.harvest_model", "Harvest",
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: harvest → aux → main.",
    ),
    (
        "memory.facts_model", "Facts",
        "One model, or a list to try in order. Leave blank to use the memory harvest model, then the fast "
        "model, then the main model.",
        "Inheritance: facts → harvest → aux → main.",
    ),
    (
        "memory.select_model", "Memory selection",
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: memory_select → aux → main.",
    ),
    (
        "memory.gist_model", "Chat gist",
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: memory_gist → aux → main.",
    ),
    (
        "goal.eval_model", "Goal verification",
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: goal_eval → aux → main.",
    ),
    (
        "soul.drift.judge.model", "Drift judge",
        "One model, or a list to try in order. Leave blank to use the fast model, then the main model.",
        "Inheritance: soul_drift_judge → aux → main.",
    ),
    (
        "knowledge.image_describe_model", "Image describe",
        "One model, or a list to try in order. Leave blank to use the main model.",
        "Inherits the main role.",
    ),
    (
        "compaction.trigger", "Trigger",
        "Choose a share of the model's context window, a token count, or a message count. A share requires a "
        "known context-window size.",
        "Value formats: fraction:0.8, tokens:120000, or messages:80.",
    ),
    (
        "compaction.max_tokens", "Token ceiling",
        "Summarize history when it reaches this token count or the chosen trigger, whichever comes first. "
        "This prevents a model with a one-million-token window from waiting until 800,000 tokens. Set 0 for "
        "no separate ceiling.",
        "",
    ),
    (
        "compaction.system_thread_max_tokens", "System-thread token ceiling",
        "Use a lower token ceiling for background system conversations, such as scheduled activity checks. "
        "Summarize when this ceiling or the chosen trigger is reached, whichever comes first, to keep their "
        "context small. Chat conversations are unaffected. Set 0 for no separate background ceiling.",
        "Applies only to system:* threads, including system:activity.",
    ),
    (
        "watches.enabled", "Enable watches",
        "Let the agent create, list, update and clear watches to monitor several outside conditions at once. "
        "Turning this off does not delete saved watches. Watches created by you or a plugin are still "
        "checked.",
        "Enables create_watch, list_watches, update_watch and clear_watch.",
    ),
    (
        "watches.interval", "Poll cadence (seconds)",
        "How often the background check verifies active watches. Each watch's own interval sets its minimum "
        "time between checks. Values below 5 seconds are raised to 5 seconds.",
        "Per-watch interval key: interval_s.",
    ),
    (
        "watches.keep_terminal_h", "Keep finished watches (hours)",
        "How long a completed or expired watch stays listed before a background check deletes it. Set 0 to "
        "keep it forever. Earlier versions kept every watch forever, so lists could grow without limit during "
        "repeated monitoring.",
        "",
    ),
    (
        "self_improvement.enabled", "Enable self-improvement reviews",
        "After a goal or tracked task finishes, review the conversation for lasting improvements to "
        "Personality and skills. Requires the scheduler; runtime status warns if it is unavailable. Off by "
        "default. Automatic modes let the agent make lasting changes to itself. Proposal mode restricts the "
        "tools it can use.",
        "Requires middleware.scheduler.",
    ),
    (
        "self_improvement.soul_md", "Personality changes",
        "How a self-improvement review handles worthwhile changes to Personality.",
        "Personality is stored in SOUL.md.",
    ),
    (
        "self_improvement.skills", "Skill changes",
        "How a self-improvement review handles creating, updating and deleting skills. Automatic writes are "
        "blocked for shared stores without separate layers, because their change history would stay private "
        "to one agent and could not support shared rollback.",
        "",
    ),
    (
        "self_improvement.distillation", "Post-goal review",
        "After a goal finishes, choose whether reviews are off, only propose changes, or apply changes "
        "allowed by the settings above.",
        "",
    ),
    (
        "middleware.knowledge", "Use knowledge in replies",
        "",
        "",
    ),
    (
        "middleware.memory", "Use memory in replies",
        "",
        "",
    ),
    (
        "middleware.audit", "Record an activity log",
        "",
        "",
    ),
    (
        "quiet_hours.enabled", "Enable quiet hours",
        "Hold routine notifications for one digest. Urgent notifications and questions still arrive "
        "immediately.",
        "",
    ),
    (
        "push.all_notices", "Push every notification",
        "Off: only questions and urgent notifications reach your devices. On: every notification does.",
        "",
    ),
    (
        "web.search_provider", "Search provider",
        "Where the agent sends web searches. Tavily and Firecrawl use API keys from environment variables. If "
        "the chosen provider fails, DuckDuckGo answers instead.",
        "Tool: web_search. Environment variables: TAVILY_API_KEY and FIRECRAWL_API_KEY.",
    ),
    (
        "web.searxng_url", "SearXNG URL",
        "Base URL of the SearXNG service you run.",
        "For basic auth, set both SEARXNG_BASIC_AUTH_USER and SEARXNG_BASIC_AUTH_PASS as environment "
        "variables. Never put the login in the config file.",
    ),
    (
        "web.extract_provider", "Extract provider",
        "Where fetch_url sends pages to read their rendered text. If the chosen provider fails, the plain "
        "fetch answers instead. Keys come from the FIRECRAWL_API_KEY or TAVILY_API_KEY environment "
        "variable.",
        "",
    ),
    (
        "spend_cap.daily_cost_soft_limit", "Daily cost soft limit (USD)",
        "Send one notification a day when unattended cost passes this amount, before the hard limit pauses "
        "work. Set 0 for no notification.",
        "",
    ),
    (
        "spend_cap.daily_token_soft_limit", "Daily token soft limit",
        "Send one notification a day when unattended token use passes this count, before the hard limit "
        "pauses work. Set 0 for no notification.",
        "",
    ),
    (
        "background.auto_resume", "Push-resume on completion",
        "When a background job finishes, immediately start a turn in its original conversation so the agent "
        "reviews the report and briefs you. Off: the report waits until you start the next turn in that "
        "conversation.",
        "Design reference: ADR 0070.",
    ),
    (
        "devices.idle_ttl_days", "Paired device idle expiry (days)",
        "A paired phone or tablet with Limited access expires after this many days without use. It shows "
        "Expired in Paired devices. Pair it again to use it. Set 0 to never expire. Full-access devices never "
        "expire.",
        "",
    ),
    # Settings readability 3c: Knowledge and memory field text.
    (
        "knowledge.top_k", "Knowledge results per reply",
        "",
        "",
    ),
    (
        "knowledge.inject_namespaces", "Knowledge groups used in replies",
        "Limit knowledge automatically added to replies to these groups. Separate entries with commas or "
        "new lines. Enter two double quotation marks to include knowledge without a group; a blank line is "
        "ignored. Leave the list empty to allow all knowledge, as before. Searches the agent requests for "
        "memories or imported documents are not affected.",
        'Groups are namespaces. Enter "" for an empty namespace. Search tools: memory_search and '
        "knowledge_search.",
    ),
    (
        "knowledge.inject_min_trust", "Minimum trust for knowledge in replies",
        "Minimum trust level for knowledge automatically added to a reply. Choose 1 to include everything, "
        "ranking lower-trust results below higher-trust results. Choose 2 to exclude imported or outside "
        "content, including web pages, YouTube, PDFs and media. Choose 3 to include only knowledge you "
        "wrote. The agent can still search excluded memories and documents when needed, with their trust "
        "level shown.",
        "On-demand memory_search and knowledge_search are not filtered by this setting.",
    ),
    (
        "context.prior_sessions", "Prior-session digest",
        'Choose which past conversations to summarize for each turn. "newest", the default, adds one '
        'attributed line for each recent conversation, as before. "relevant" includes only conversations '
        'matching the current question, best matches first. It uses "newest" if the question is empty or '
        'the search index is unavailable. "off" adds no automatic digest, but the agent can still search '
        "and read past conversations when needed. The current conversation's summary is never included as a"
        " past conversation.",
        "Relevant matching uses full-text session search. On-demand tools: session_search and recall_session.",
    ),
    (
        "knowledge.hot_write_confirm", "Require approval for always-on memory",
        "Prevent the agent from saving always-on memory and tell it to ask you instead. Only you can add "
        "facts used in every turn, through the knowledge browser or memory inspector. Every always-on write"
        " records an event whether this setting is on or off.",
        'Blocks memory_save with delivery "always" and knowledge_ingest with domain "hot". Each write emits'
        " memory.hot_written.",
    ),
    (
        "knowledge.scope", "Knowledge sharing",
        'Choose how this agent uses knowledge. "scoped" uses private knowledge only. "shared" uses the '
        'shared knowledge store on this computer. "layered" reads shared and private knowledge, saves '
        "privately, and shares proven facts. Leave blank for private knowledge only. Agents using shared or"
        " layered knowledge must use the same embedding model.",
        "",
    ),
    (
        "knowledge.embeddings", "Semantic recall (embeddings)",
        "Search by meaning as well as keywords, then combine the results. Requires the gateway to provide "
        "the embedding model. Off, or if that model is unavailable, search uses keywords only.",
        "Combines FTS5 and vector search with reciprocal rank fusion (RRF).",
    ),
    (
        "knowledge.transcribe_model", "Transcription model",
        "Gateway speech-to-text model for importing audio and video, such as whisper-1. Leave blank to turn"
        " off audio and video import. Importing video requires ffmpeg on this computer to extract its "
        "audio.",
        "Uses the OpenAI-compatible /audio/transcriptions endpoint.",
    ),
    (
        "knowledge.vector_k", "Search candidates to combine",
        "How many keyword and meaning-based search candidates to combine before selecting the final "
        "results. A larger pool can find more relevant knowledge but is slightly slower.",
        "FTS5 and vector candidates are combined with reciprocal rank fusion (RRF), before the top-k cut.",
    ),
    (
        "knowledge.rrf_k", "Search rank balance",
        "Control how much a result's rank affects its combined search score. Higher values reduce the "
        "difference between ranks. The standard default is 60.",
        "Reciprocal rank fusion constant, k.",
    ),
    (
        "knowledge.min_score", "Recall relevance floor",
        "Exclude combined search results below this score, so weak matches are not added to unrelated "
        "replies. Set 0 to keep all results. Scores do not use a fixed scale, so adjust this by checking "
        "the results.",
        "RRF scores are not normalized.",
    ),
    (
        "knowledge.contextual_enrichment", "Contextual enrichment",
        "Before indexing a split document, ask the fast model to add one line explaining how each piece "
        "fits the whole document. This improves meaning-based and keyword search. It costs one fast-model "
        "call per piece during import, not during searches. Off by default.",
        "Uses Anthropic's Contextual Retrieval approach.",
    ),
    (
        "checkpoint.db_path", "Conversation history database",
        "SQLite path for per-session chat history (survives restarts). Blank = in-memory.",
        "",
    ),
    (
        "checkpoint.vacuum", "History: reclaim disk after prune",
        "Reclaim disk space after deleting old history by shrinking the write log and database. Older "
        "databases reuse freed space but cannot shrink while the server runs, because that would block "
        "writes. A one-time migration with the server stopped enables shrinking. The next startup can do "
        "this using the setting below, or you can run the history migration command.",
        "Truncates the WAL and uses incremental vacuum. Legacy databases have auto_vacuum=NONE. Migration "
        "runs PRAGMA auto_vacuum=INCREMENTAL; VACUUM;. Manual command: protoagent checkpoint migrate.",
    ),
    (
        "checkpoint.vacuum_legacy_on_start", "History: migrate older database at startup",
        "At startup, before opening history, migrate an older database so it can return freed space to "
        "disk. This happens once, only when at least half the file or 256 MB is free space and the disk has"
        " enough room. That startup takes a few extra seconds. Off: the database keeps reusing freed space "
        "but does not shrink.",
        "Converts auto_vacuum=NONE using PRAGMA auto_vacuum=INCREMENTAL; VACUUM;.",
    ),
    (
        "checkpoint.prune_on_write", "History: prune on every write",
        "Apply the per-conversation history limit after every save, not only during scheduled cleanup. This"
        " keeps one long turn from growing history without limit. Keep the latest saved states needed to "
        "resume, including those needed by a running helper agent. Off: only scheduled cleanup trims "
        "history.",
        "",
    ),
    (
        "checkpoint.alert_db_mb", "History: alert when database exceeds (MB)",
        "Show a warning banner when the history database and its write log exceed this size. The managing "
        "agent also checks each local agent's history. Set 0 for no alert.",
        "Size includes checkpoints.db and its WAL.",
    ),
    (
        "knowledge.facts", "Extract semantic facts",
        "When a conversation is retired, also use the fast model to extract lasting facts and combine them "
        "with stored knowledge. This runs as part of the conversation summary process.",
        "",
    ),
    (
        "memory.whole_store_weak_score", "Weak similarity threshold",
        "Select memories from the whole store only when the best result from the usual search scores below "
        "this value.",
        "The score is top-k cosine similarity.",
    ),
    (
        "memory.session_gist", "Conversation summaries",
        "Generate a short gist after a chat goes quiet and has four new messages.",
        "",
    ),
    (
        "memory.gist_idle_seconds", "Quiet time before a summary (seconds)",
        "Quiet time before generating a session gist.",
        "",
    ),
    # Settings readability 3d: Tracing and Plugins field text.
    (
        "tracing.enabled", "Send traces to Langfuse",
        "Send each turn's tool calls, model calls and helper agent activity to Langfuse. Usage records "
        "can then link to their detailed trace. Requires the key pair below. Keys set through "
        "environment variables take priority and enable tracing even when this is off.",
        "Environment overrides: LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY.",
    ),
    (
        "tracing.host", "Langfuse URL",
        "Langfuse service URL, such as https://cloud.langfuse.com. Leave blank to use the URL from the "
        "environment first, then the bundled Docker address. That default works only inside the bundled "
        "Docker setup. An agent started from the desktop needs a reachable URL here or in the "
        "environment. This setting applies only to the keys below. Keys supplied through the "
        "environment always use the environment's URL, never this setting.",
        "Blank fallback: LANGFUSE_HOST, then http://host.docker.internal:3001. Credentials from "
        "LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY use LANGFUSE_HOST exclusively. See issue #3039.",
    ),
    (
        "tracing.public_key", "Langfuse public key",
        "Saved in local secret storage and never shown back. Leave blank to keep the saved value.",
        "Stored in secrets.yaml.",
    ),
    (
        "tracing.secret_key", "Langfuse secret key",
        "Saved in local secret storage and never shown back. Leave blank to keep the saved value.",
        "Stored in secrets.yaml.",
    ),
    (
        "media.public", "Serve media without auth",
        "Let anyone open images, audio and video created by tools, without signing in. Off, the "
        "default: each file opens only through its signed link or with an access token. Turn this on "
        "only if every saved media file should be public.",
        "Path: /media/<file>.",
    ),
    (
        "media.remote_link_ttl_s", "Remote file-link lifetime (seconds)",
        "How long a file link given to outside agents or model clients stays valid. The default is "
        "604,800 seconds (7 days). The maximum is 31,536,000 seconds (1 year). Set 0 to never expire. "
        "Links shown in the console never expire.",
        "Applies to A2A peers and /v1 clients.",
    ),
    (
        "plugins.allow_unbundled_deps", "Install unbundled plugin deps (desktop)",
        "Let the desktop app install the Python packages a plugin needs, instead of refusing them. "
        "Packages are installed in a folder for this agent. Off by default, because installed packages "
        "can run code. Has no effect outside the packaged desktop app.",
        "Installs declared pip dependencies as pure-Python wheels into a per-instance folder. See ADR "
        "0093.",
    ),
    (
        "commons.path", "Shared skills location",
        "Shared skill library read by every agent on this computer. Leave blank to use the default location.",
        "",
    ),
    (
        "mcp.scope", "Connector sharing",
        "Choose which connectors this agent uses: only those added to this agent, or those plus connectors "
        "shared with every agent on this computer. Leave unset to use only this agent's connectors. A shared "
        "connector runs on every agent with its saved secrets. Share only connectors you trust.",
        "",
    ),
    (
        "filesystem.enabled", "Filesystem tools",
        "Let the agent list, read, search, write and edit files, and run commands within its allowed projects. "
        "Off: none of these tools are available. If no projects are configured, a default project with read "
        "and write access is provided.",
        "The command tool is run_command. The default project is named workspace.",
    ),
    (
        "filesystem.allow_run", "Allow shell commands",
        "Let the agent run arbitrary shell commands in a project folder, using the server user's permissions. "
        "Off: the command tool is not created, so the model cannot see or call it. File reading and writing "
        "tools remain available. This fully turns off shell access.",
        "Controls run_command.",
    ),
    (
        "filesystem.run_requires_approval", "Require approval per command",
        "Ask for your approval before running each shell command or Python script. Scripts run as the server "
        "user and can do anything a shell command can, so turning this off removes the check for both. Turn "
        "this off only in a hardened container or a trusted autonomous deployment.",
        "Applies to run_command and execute_code. Without it, execute_code can get around shell approval. "
        "Approval is human-in-the-loop (HITL).",
    ),
    (
        "filesystem.write_requires_approval", "Ask before changing existing files",
        "Ask for your approval before the agent replaces or edits an existing file. "
        "The agent never asks for approval when creating a new file.",
        "",
    ),
    (
        "filesystem.compact_command_output", "Compact command output",
        "Shorten long output from successful shell commands. Remove formatting codes, collapse repeated lines, "
        "and keep the beginning and end. Failed commands are never shortened. Full output is saved to a "
        "separate file whose name appears in the result.",
        "Applies to run_command output; removes ANSI codes.",
    ),
    (
        "filesystem.editor_command", "Open-in-editor command",
        "Your desktop editor's command, such as `zed`, `code -g` or `cursor -g`. When set, the agent can open "
        "a file at a chosen line in that editor on this computer. Access stays limited to managed projects, "
        "like other file tools. Leave empty to make this unavailable. Useful only when the agent runs on your "
        "own desktop.",
        "Enables open_in_editor.",
    ),
    (
        "filesystem.shell_first", "Shell-first file browsing",
        "Let the main agent browse folders and search files with shell commands instead of separate browsing "
        "tools. Remove those tools and their descriptions from its prompt. Applies only when shell commands "
        "run without approval and the computer is not running Windows; otherwise each read would need "
        "approval. File reading, editing and writing tools remain. Helper agents keep all read tools.",
        "Hides list_dir, find_files and search_files; uses ls, find and rg through run_command. Keeps "
        "read_file, edit_file and write_file.",
    ),
    (
        "filesystem.code_pane", "Code pane",
        "Explore files and review diffs beside chat. Edit and save in writable projects. When on, the agent can show a file at a chosen "
        "line with a note. File paths in tool output open in the Code pane, and Settings → Chat → Open files "
        "in offers protoAgent. Off, the default: the tool and pane are unavailable, and file links open in "
        "your external editor.",
        "Enables show_code. Design reference: ADR 0112.",
    ),
    (
        "filesystem.editor_handoff", "Continue chat in the editor",
        "When the agent opens a file in your editor, also hand over this chat. A new agent conversation "
        "started in Zed for that project within 2 minutes continues this conversation instead of starting "
        "fresh. Off: only open the file.",
        "Trigger: open_in_editor. Zed integration: protoagent-acp.",
    ),
    (
        "tools.fleet_diagnostics.enabled", "Let the model inspect your agents",
        "Let the model use limited, read-only diagnostics about your agents. Off by default. Diagnostics still "
        "require operator authentication.",
        "Enables fleet_diagnostics.",
    ),
    (
        "tools.fleet_demo.enabled", "Expose demo-agent tools to the model",
        "Let the managing agent create temporary demo agents. These tools can act only on demo agents they "
        "created, never on regular agents. Off by default.",
        "Enables fleet_demo_* tools. Created agents are stamped `demo: true`.",
    ),
    (
        "tools.fleet_demo.max_live", "Demo agents: live cap",
        "Maximum demo agents running at once. Another cannot be created until one is deleted or expires.",
        "",
    ),
    (
        "tools.fleet_demo.ttl_hours", "Demo agents: lifetime (hours)",
        "How many hours a demo agent can exist before deletion. Expired demo agents are deleted before each "
        "new one is created.",
        "",
    ),
    (
        "onboarding.allow", "Allowed sources",
        "Repository source patterns, written as website/owner/repository, for any Git service. For example, "
        "github.com/protoLabsAI/* or gitlab.com/acme/*. Only repositories matching a pattern can be cloned. "
        "Registering a local folder only needs the onboarding root.",
        "Uses the same pattern matching as plugins.sources.allow.",
    ),
    (
        "tools.disabled", "Turned-off tools",
        "Tools this agent cannot use, one per line. This covers built-in tools, plugin tools, Connector tools, "
        "file tools and tools for helper agents and outside agents. Changes apply when you save.",
        "Enter exact tool names, such as run_command. The agent graph rebuilds on save.",
    ),
    (
        "tools.subagent_only", "Tools only helper agents can use",
        "Tools the main agent cannot use directly, one per line. A helper agent can still use them if its "
        "allowed list includes them. The main agent reaches them only by giving work to that helper agent. "
        "Changes apply when you save.",
        "Enter exact tool names. The lead delegates with `task`.",
    ),
    (
        "filesystem.run_command_env_passthrough", "Environment variables for commands",
        "Shell commands run project code, such as tests, builds and scripts, without this agent's identity and "
        "without values that look like credentials. This stops a test suite from acting as this agent or "
        "writing into its data. List exact variable names, one per line, to keep anyway. For example, a GitHub "
        "token for a project that uses the GitHub command-line tool.",
        "Applies to run_command. Removed: A2A_AUTH_TOKEN, AGENT_NAME, PROTOAGENT_*, *_API_KEY, *_TOKEN, "
        "*_SECRET and similar. Example entry: GH_TOKEN for gh.",
    ),
    (
        "filesystem.run_auto_approve", "Commands that skip approval",
        "Command beginnings, one per line, such as git status, git diff or npx vitest run, that run without "
        "asking. Matching is word by word from the start, so git diff also covers git diff --stat, but not git "
        "difftool. Commands with special shell characters always ask. List commands that mostly read. A test "
        "runner runs project code the agent can edit. Entries that are too broad, such as npx, sh or git "
        "alone, are ignored.",
        "Shell metacharacters that always ask: ; & | $ ` ( ) < > * ? ~ and similar.",
    ),
    # Settings readability 5a — Owner & access and Secrets manager.
    (
        "identity.operator", "Operator",
        "Your name. Every agent on this computer is told it works for you.",
        "",
    ),
    (
        "auth.token", "Access token",
        "Access token for agent connections. Saved in local secret storage. Changes apply immediately.",
        "A2A bearer token; stored in secrets.yaml. This is also the operator credential.",
    ),
    (
        "auth.federation_token", "Token for other agents",
        "Optional separate token for other agents. It allows agent communication and model requests, but not "
        "operator controls; your access token still allows those controls. Give outside agents this token "
        "instead of your access token. Saved in local secret storage. Changes apply immediately.",
        "A2A credential scoped to /a2a and /v1, denied /api. Stored in secrets.yaml.",
    ),
    (
        "secrets_manager.enabled", "Pull secrets from a manager",
        "Get secrets from Infisical at startup, when settings reload and at each refresh interval, and make "
        "them available as environment variables. An environment variable you set yourself still takes "
        "priority. Secrets saved in local secret storage take priority over everything.",
        "Values fill the environment fallback tier. Local secret storage is secrets.yaml.",
    ),
    (
        "secrets_manager.environment", "Environment",
        "The Infisical environment to use, such as dev, staging or prod. The development test agent can use "
        "a different environment from your main agent.",
        "Value is the environment slug.",
    ),
    (
        "secrets_manager.client_id", "Machine identity client ID",
        "Infisical sign-in ID for this computer. Saved in local secret storage and never shown back. You can "
        "set it as an environment variable instead.",
        "Universal-auth machine identity. Stored in secrets.yaml. Environment variable: INFISICAL_CLIENT_ID.",
    ),
    (
        "secrets_manager.client_secret", "Machine identity client secret",
        "Saved in local secret storage and never shown back. You can set it as an environment variable "
        "instead. This ID and secret are the only secrets that must stay on this computer. Everything else "
        "can live in Infisical.",
        "Stored in secrets.yaml. Environment variable: INFISICAL_CLIENT_SECRET.",
    ),
    (
        "secrets_manager.override_env", "Prefer the manager's values",
        "By default, a key already set on this computer is used instead of the manager's value. Turn this on "
        "to use the manager's value, so rotated keys take effect.",
        "Pre-existing environment variables shadow manager values unless this is on.",
    ),
    (
        "secrets_manager.refresh_seconds", "Refresh interval (seconds)",
        "Check the manager again on this interval, so rotated keys take effect without a restart. Set 0 to "
        "check only at startup and when settings reload.",
        "",
    ),
    (
        "secrets_manager.required", "Required at startup",
        "Don't start if the manager can't be reached. By default the agent warns and starts with the keys it "
        "already has.",
        "",
    ),
    # Settings readability 6a — Runtime and Network.
    (
        "runtime.memory_ceiling_mb", "Memory limit (MB)",
        "Warn when this agent's memory use passes this amount. Set 0 to turn this off. The operating "
        "system provides no memory limit for this process, and macOS does not allow one. Without this "
        "warning, a memory leak may continue until this computer runs out of memory.",
        "Measures resident memory (RSS).",
    ),
    (
        "runtime.memory_ceiling_exit", "Stop when memory passes the limit",
        "Off by default: passing the memory limit only shows a warning. Turn this on only if another "
        "program monitors and restarts the server. The server then stops when it passes the limit. "
        "Stopping during a turn loses that turn, so this is your decision.",
        "Exits with code 75 (EX_TEMPFAIL).",
    ),
    (
        "runtime.autostart_on_boot", "Start this agent when you sign in",
        (
            "Start this agent when you sign in to this computer."
            if sys.platform in _AUTOSTART_INFO
            else "Start this agent when you sign in to this computer. Not available on this system yet; "
            "the switch says so instead of failing silently."
        ),
        _AUTOSTART_INFO.get(sys.platform, ""),
    ),
    (
        "network.bind", "Listening address",
        "Network address the server listens on. 127.0.0.1 accepts connections from this computer only, "
        "the safe default. 0.0.0.0 accepts connections from every network; set an access token first. An "
        "address given when the server starts takes priority.",
        "Startup flag: --host. Environment fallback: PROTOAGENT_HOST. The access token protects the A2A "
        "endpoint.",
    ),
    (
        "network.trusted_proxies", "Trusted reverse proxies",
        "IP addresses or address ranges of reverse proxies in front of this server, one per line. Only "
        "these proxies, and this computer, may report a visitor's original address. Leave empty unless a "
        "proxy at another address, such as a Docker network or another computer, forwards traffic here. "
        "Without it, every visitor behind that proxy looks like the proxy and they share one limit on "
        "pairing attempts.",
        "Accepts IPs or CIDRs. Controls X-Forwarded-For and X-Forwarded-Proto; loopback is always "
        "trusted. Environment fallback: FORWARDED_ALLOW_IPS.",
    ),
    (
        "network.public_console_url", "Public console URL",
        "Your own HTTPS address for this agent's console, such as https://agent.example.com, served by a "
        "proxy you run (Cloudflare Tunnel, nginx or Caddy). When set, Paired devices can pair a phone "
        "without Tailscale. Use https and the site address only, with no path. This requires an access "
        "token: anyone on the internet can reach the sign-in page, so put Cloudflare Access or another "
        "sign-in proxy in front of it. Leave empty to keep the console private.",
        "Environment fallback: PROTOAGENT_PUBLIC_CONSOLE_URL.",
    ),
    (
        "network.public_url", "Public URL",
        "The address other agents and your other devices use to reach this agent, such as "
        "https://box.tailnet.ts.net (Tailscale HTTPS) or http://100.x.y.z:7870. The agent's public "
        "profile shows it. Links in answers, such as images, files and console links, use it instead of "
        "127.0.0.1, so they open on a phone. Other Agents on this computer advertise addresses based on "
        "it. Leave empty if this computer is reached only locally. An environment variable takes priority "
        "when set.",
        "Advertised on the agent card. Agents advertise <this>/agents/<id>. A2A_PUBLIC_URL takes "
        "priority.",
    ),
    (
        "egress.allowed_hosts", "Websites the agent may reach",
        "Websites the agent may open, one per line. Start an entry with *. to include subdomains, such as "
        "*.github.com. Leave empty to allow any public website; a built-in guard still blocks private, "
        "local and cloud-metadata addresses. When set, only listed websites are allowed. Your configured "
        "model gateway is always allowed, so you do not need to list it. This list also sets the "
        "OpenShell sandbox network policy.",
        "Applies to fetch_url. The guard blocks SSRF targets. The model gateway is set in Connections.",
    ),
    # Settings readability 6b: managing-agent, discovery and keep-warm rows.
    (
        "fleet.member_restart_enabled", "Let the managing agent restart Agents",
        "Let the managing agent ask for approval to start or restart one local agent while it is idle. "
        "Agents you stopped stay stopped.",
        "The managing agent is the fleet hub.",
    ),
    (
        "fleet.health.enabled", "Monitor Agents' health",
        "Notify the managing agent's inbox when an agent exits, stops responding, gets stuck or recovers. "
        "Automatic recovery requires the separate restart setting.",
        None,
    ),
    (
        "fleet.health.interval_seconds", "Health check interval (seconds)",
        "Seconds between the managing agent's health checks of Agents.",
        None,
    ),
    (
        "fleet.health.failure_threshold", "Failed checks before notification",
        "Failed checks in a row before you are notified that an agent is not responding.",
        None,
    ),
    (
        "fleet.health.restart_dead", "Restart crashed Agents",
        "Restart local agents that are set to start automatically, within the limits below. Agents you "
        "stopped stay stopped.",
        None,
    ),
    (
        "fleet.health.max_attempts", "Restart attempt limit",
        "Maximum restart attempts within the restart window. After that, you are notified and restarts stop.",
        None,
    ),
    (
        "fleet.health.window_seconds", "Restart window (seconds)",
        "Recent period used to count restart attempts. Starts that succeed but do not last are counted too.",
        "Rolling window.",
    ),
    (
        "fleet.health.backoff_seconds", "Wait between restarts (seconds)",
        "Minimum wait between restart attempts. A retry runs at the first health check after the wait.",
        None,
    ),
    (
        "fleet.port_base", "First agent port",
        "Starting network port for Agents on this computer. Each agent uses the next port up, unless it "
        "has its own port.",
        "TCP. Agents get port_base+1, +2, …",
    ),
    (
        "fleet.discovery.port_min", "Discovery scan: min port",
        "Lowest port, included, that agent discovery checks on your local network or tailnet.",
        None,
    ),
    (
        "fleet.discovery.mdns", "Local network discovery",
        "Announce this agent on your local network and find other agents there automatically. Off by "
        "default, for privacy and security: the agent stays quiet on the network unless you turn this on. "
        "Tailnet discovery and manual registration work either way. The Agents list for this computer is "
        "unaffected, because it reads agents from disk.",
        "Uses the mDNS/Bonjour service _protoagent._tcp. Default set in #1802.",
    ),
    (
        "fleet.warm.max", "Running agents limit",
        "Maximum Agents kept running at once. Beyond this, the least recently active agents are stopped. "
        "Set 0 for no limit.",
        "Least-recently-used (LRU) eviction. Environment fallback: PROTOAGENT_FLEET_MAX_WARM.",
    ),
    (
        "fleet.warm.grace_seconds", "Recent-use protection (seconds)",
        "Do not stop an agent used within this many seconds, because it may be in the middle of a turn. "
        "Set 0 to always stop the least recently used agent.",
        "Environment fallback: PROTOAGENT_FLEET_WARM_GRACE.",
    ),
    (
        "fleet.autostart", "Agents to start automatically",
        "Agents, by ID or display name, that the managing agent starts or restarts when it starts. After a "
        "container is recreated or this computer restarts, these Agents come back automatically instead of "
        "waiting for you to start them. One per line.",
        "Environment fallback: PROTOAGENT_FLEET_AUTOSTART, comma-separated.",
    ),
])
def test_settings_pane_field_copy(key, label, description, info):
    fields = {f["key"]: f for group in build_schema(LangGraphConfig()) for f in group["fields"]}
    field = fields[key]
    assert field["label"] == label
    assert field["description"] == description
    if info:
        assert field["info"] == info
    else:
        assert "info" not in field


_SLICE_6B_KEYS = [
    "fleet.member_restart_enabled", "fleet.health.enabled", "fleet.health.interval_seconds",
    "fleet.health.failure_threshold", "fleet.health.restart_dead", "fleet.health.max_attempts",
    "fleet.health.window_seconds", "fleet.health.backoff_seconds", "fleet.port_base",
    "fleet.discovery.port_min", "fleet.discovery.mdns", "fleet.warm.max", "fleet.warm.grace_seconds",
    "fleet.autostart",
]


@pytest.mark.parametrize("key", _SLICE_6B_KEYS)
def test_slice_6b_visible_text_has_no_jargon(key):
    """Settings readability 6b — the visible label and description carry no hub/fleet/member,
    LRU, env-var or mDNS jargon; that detail lives in `info` only."""
    fields = {f["key"]: f for group in build_schema(LangGraphConfig()) for f in group["fields"]}
    visible = fields[key]["label"] + " " + fields[key]["description"]
    for term in ("hub", "fleet", "member", "LRU", "PROTOAGENT_", "mDNS"):
        assert term.lower() not in visible.lower(), (key, term)


_SLICE_4A_KEYS = [
    "commons.path", "mcp.scope", "filesystem.enabled", "filesystem.allow_run",
    "filesystem.run_requires_approval", "filesystem.write_requires_approval",
    "filesystem.compact_command_output", "filesystem.editor_command",
    "filesystem.shell_first", "filesystem.code_pane", "filesystem.editor_handoff",
    "tools.fleet_diagnostics.enabled", "tools.fleet_demo.enabled", "tools.fleet_demo.max_live",
    "tools.fleet_demo.ttl_hours", "onboarding.allow", "tools.disabled", "tools.subagent_only",
    "filesystem.run_command_env_passthrough", "filesystem.run_auto_approve",
]


@pytest.mark.parametrize("key", _SLICE_4A_KEYS)
def test_tools_and_file_access_visible_text_has_no_tool_names(key):
    """Settings readability 4a — tool names stay in Info, never in the visible label or description."""
    fields = {f["key"]: f for group in build_schema(LangGraphConfig()) for f in group["fields"]}
    shown = f'{fields[key]["label"]} {fields[key]["description"]}'
    for banned in ("run_command", "write_file", "edit_file", "fleet_", "open_in_editor", "show_code", "this machine"):
        assert banned not in shown, (key, banned)


def test_technical_value_fields_keep_their_input_type():
    """Settings readability 4a reworded these fields; their list editors must not change."""
    fields = {f["key"]: f for group in build_schema(LangGraphConfig()) for f in group["fields"]}
    for key in ("tools.disabled", "tools.subagent_only", "filesystem.run_command_env_passthrough",
                "filesystem.run_auto_approve"):
        assert fields[key]["type"] == "string_list", key


_SLICE_5A_KEYS = [
    "identity.operator", "auth.token", "auth.federation_token", "secrets_manager.enabled",
    "secrets_manager.environment", "secrets_manager.client_id", "secrets_manager.client_secret",
    "secrets_manager.override_env", "secrets_manager.refresh_seconds", "secrets_manager.required",
]


@pytest.mark.parametrize("key", _SLICE_5A_KEYS)
def test_owner_access_and_secrets_visible_text_has_no_jargon(key):
    """Settings readability 5a — file names, env vars and endpoints stay in Info, never in the
    visible label or description."""
    fields = {f["key"]: f for group in build_schema(LangGraphConfig()) for f in group["fields"]}
    for banned in ("secrets.yaml", "INFISICAL_", "A2A", "/api", "boot", "this machine"):
        assert banned not in fields[key]["description"], (key, banned)
        assert banned not in fields[key]["label"], (key, banned)


def test_owner_access_and_secrets_keep_their_shape():
    """Settings readability 5a changed copy only — types, scopes, dependencies and the
    credential plane stay as they were."""
    fields = {f.key: f for f in FIELDS}
    for key in ("auth.token", "auth.federation_token"):
        assert fields[key].type == "secret" and fields[key].credential_plane, key
    assert fields["identity.operator"].scope == "host"
    for key in _SLICE_5A_KEYS[3:]:
        expected = None if key == "secrets_manager.enabled" else {"key": "secrets_manager.enabled"}
        assert fields[key].depends_on == expected, key


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_autostart_copy_matches_platform(monkeypatch, platform):
    import runpy

    import graph.settings_schema as settings_schema

    # Evaluate the import-time platform check without reloading the shared module.
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", platform)
        schema = runpy.run_path(settings_schema.__file__)
    fields = {
        f["key"]: f for group in schema["build_schema"](LangGraphConfig()) for f in group["fields"]
    }
    field = fields["runtime.autostart_on_boot"]
    assert field["label"] == "Start this agent when you sign in"
    assert field["description"] == "Start this agent when you sign in to this computer."
    if platform == "darwin":
        assert field["info"] == "Installs or removes a macOS LaunchAgent."
    elif platform == "linux":
        assert "systemd user unit" in field["info"] and "loginctl enable-linger" in field["info"]
    else:
        assert field["info"] == "Installs or removes a Task Scheduler task that runs when you sign in."


def test_autostart_copy_on_an_unsupported_platform(monkeypatch):
    import runpy

    import graph.settings_schema as settings_schema

    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "freebsd14")
        schema = runpy.run_path(settings_schema.__file__)
    fields = {
        f["key"]: f for group in schema["build_schema"](LangGraphConfig()) for f in group["fields"]
    }
    field = fields["runtime.autostart_on_boot"]
    assert field["description"] == (
        "Start this agent when you sign in to this computer. Not available on this system yet; "
        "the switch says so instead of failing silently."
    )
    assert "info" not in field
