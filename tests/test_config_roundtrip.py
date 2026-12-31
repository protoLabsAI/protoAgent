"""Characterization tests for graph/config.py + graph/config_io.py.

These freeze TODAY's behavior of:
  - LangGraphConfig.from_yaml (the YAML -> dataclass parse, including the
    secret overlay, deep-nesting, list-coercion, key-rename and per-field
    subagent fallbacks)
  - config_to_dict (the dataclass -> nested-dict serialization the UI uses)
  - the config_to_dict -> apply_updates_to_yaml -> from_yaml round-trip

Values are captured by RUNNING the real code (not guessed) and embedded as
literals so a future refactor that drops or mis-parses a field fails loudly.
"""

import dataclasses
import textwrap
from pathlib import Path

import pytest

from graph.config import LangGraphConfig, Provider, SubagentDef
from graph.config_io import (
    apply_updates_to_yaml,
    config_to_dict,
    load_yaml_doc,
    save_yaml_doc,
)

from graph.settings_schema import FIELDS

EXAMPLE_PATH = "config/langgraph-config.example.yaml"

# config_to_dict is FIELDS-driven (graph/config_io.py §A) plus a small set of explicit
# non-FIELDS "legacy" keys (§B). So the SHAPE it emits derives from the schema — only the
# legacy extras and per-field VALUES are worth hand-maintaining. Deriving the shape means
# adding a LangGraphConfig field only touches ONE golden below (FROM_YAML_EXAMPLE_FIELDS,
# the value gate), not four parallel hand-kept lists.
_FIELDS_ATTRS = {f.attr for f in FIELDS}
_FIELDS_SECTIONS = {f.key.split(".", 1)[0] for f in FIELDS}


@pytest.fixture(autouse=True)
def _isolate_from_installed_plugins(monkeypatch):
    """Freeze the CORE config surface, independent of whatever plugins a dev has installed.

    ``from_yaml`` resolves ``plugin_config`` by DISCOVERING installed plugins (ADR 0019),
    and ``config_to_dict`` reflects it — so a dev with any plugin under ``config/plugins/``
    (dev-local, gitignored state) gets extra sections and these goldens spuriously fail,
    while CI (no plugins installed) is green. Plugin-config resolution has its own tests;
    here we pin it empty so the golden means the same thing everywhere."""
    monkeypatch.setattr("graph.config._resolve_plugin_config", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def _freeze_ui_tier_default(monkeypatch):
    """Pin the UI tier so the example's ``filesystem.allow_run`` golden is deterministic.

    The example config has no ``filesystem`` section, so ``allow_run`` resolves through
    the tier-aware app-default ``_default_filesystem_allow_run`` (#1849): ON for an
    interactive tier, OFF on a headless (``PROTOAGENT_UI=none``) instance. A dev/CI shell
    that exports ``PROTOAGENT_UI=none`` would otherwise flip the pinned
    ``filesystem_allow_run: True`` to False. Clearing the var restores the interactive
    default the golden was captured under (same isolation ``test_settings_cascade.py``
    applies when it exercises this field)."""
    monkeypatch.delenv("PROTOAGENT_UI", raising=False)
    # Same reasoning for the profile-aware prompt_cache.ttl default (#2780): a dev
    # shell running inside a fleet workspace (PROTOAGENT_HOME set) would flip the
    # pinned "5m" golden to "1h". CI never sets it; pin the interactive profile.
    monkeypatch.delenv("PROTOAGENT_HOME", raising=False)


# ---------------------------------------------------------------------------
# Golden captures (RUN the real code to confirm; never weaken to force green)
# ---------------------------------------------------------------------------

# from_yaml(example) field map. api_key/auth_token are asserted == "" and
# plugin_config is only asserted to be a dict (see test below), so they are
# OMITTED from this map.
_GOLDEN_PROVIDERS = [
    Provider(
        id="gateway",
        type="openai-compat",
        label="LiteLLM gateway",
        base_url="http://gateway:4000/v1",
        # DECLARED, not migrated (ADR 0106 / #3128): the key lives in secrets.yaml
        # `providers.gateway`, never in this file, and a registered connection does NOT
        # borrow OPENAI_API_KEY — so the entry's api_key is "" regardless of the env.
        api_key="",
    )
]

FROM_YAML_EXAMPLE_FIELDS = {
    "model_profiles": {},
    "a2a_description": "",
    "a2a_require_routable_url": False,
    "a2a_skills": [],
    "acp_agents": {},
    "agent_runtime": "native",
    "developer_channel": "prod",
    "api_base": "http://gateway:4000/v1",
    "audit_middleware": True,
    "autostart_on_boot": False,
    "stay_awake": False,
    "memory_ceiling_exit": False,
    "memory_ceiling_mb": 0,
    "aux_model": "",
    "background_auto_resume": True,
    "private_steering_enabled": True,
    "background_retention_days": 90,
    "bind_host": "127.0.0.1",
    "network_trusted_proxies": [],
    "public_console_url": "",
    "public_url": "",
    "device_idle_ttl_days": 30,
    "cache_warming_enabled": False,
    "cache_warming_interval_seconds": 3300,
    # Starter chips (#4570): the example ships no `chat:` section, so defaults hold —
    # show=True, list=None (None ⇒ the built-in defaults resolve at runtime-status build).
    "chat_show_starter_prompts": True,
    "chat_starter_prompts": None,
    "chat_template_kwargs": None,
    "checkpoint_db_path": "/sandbox/checkpoints.db",
    "checkpoint_harvest_enabled": True,
    "checkpoint_background_keep": 1,
    "checkpoint_keep_per_thread": 5,
    "checkpoint_max_age_days": 30,
    "checkpoint_prune_interval_hours": 6,
    "checkpoint_vacuum": True,
    "checkpoint_vacuum_legacy_on_start": True,
    "checkpoint_prune_on_write": True,
    "checkpoint_offload_media": True,
    "checkpoint_alert_db_mb": 5120,
    "checkpoint_alert_thread_mb": 1024,
    "commons_path": "",
    "compaction_enabled": True,
    "compaction_keep_messages": 20,
    "compaction_max_tokens": 200_000,
    "compaction_system_thread_max_tokens": 30_000,
    "pruning_enabled": True,
    "pruning_at_fraction": 0.6,
    "pruning_keep_messages": 20,
    "pruning_min_chars": 4000,
    "compaction_model": "",
    "compaction_trigger": "fraction:0.8",
    "discovery_mdns": False,
    "discovery_port_max": 7910,
    "discovery_port_min": 7860,
    "egress_allowed_hosts": [],
    "embed_model": "qwen3-embedding",
    "transcribe_model": "whisper-1",
    "image_describe_model": "",
    "enforcement_disallowed_tools": [],
    "enforcement_enabled": False,
    "enforcement_rate_limits": {},
    "filesystem_allow_run": True,
    "filesystem_bypass_allowed": True,
    "filesystem_code_pane": False,
    "filesystem_editor_command": "",
    "filesystem_editor_handoff": True,
    "filesystem_enabled": True,
    "filesystem_projects": [],
    "filesystem_run_requires_approval": True,
    "filesystem_write_requires_approval": False,
    "filesystem_delete_requires_approval": True,
    "filesystem_run_auto_approve": [],
    "filesystem_shell_first": False,
    "filesystem_run_command_env_passthrough": [],
    "filesystem_compact_command_output": True,
    "filesystem_compact_command_output_threshold": 8000,
    "fleet_member_restart_enabled": False,
    # Unattended approval policy (ADR 0124 D5): the example ships no `unattended:` section,
    # so every tier is empty and the default (deny) holds.
    "unattended_allow": [],
    "unattended_ask": [],
    "unattended_never": [],
    "fleet_health_enabled": False,
    "fleet_health_interval_seconds": 60,
    "fleet_health_failure_threshold": 3,
    "fleet_health_restart_dead": False,
    "fleet_health_max_attempts": 3,
    "fleet_health_window_seconds": 300,
    "fleet_health_backoff_seconds": 30,
    "fleet_autostart": [],
    "fleet_max_warm": 0,
    "fleet_trace_export_enabled": False,
    "fleet_port_base": 7870,
    "fleet_warm_grace_seconds": 300,
    "goal_enabled": True,
    "goal_eval_model": "",
    "goal_max_iterations": 8,
    "goal_no_progress_limit": 3,
    "goal_verify_timeout": 120.0,
    "goal_max_rounds_per_turn": 50,
    "watches_enabled": True,  # #2020 flag, back ON now the feature settled (example sets it)
    "watch_interval": 30.0,  # ADR 0067 global poll cadence (example keeps `interval:` commented)
    "watch_keep_terminal_h": 24.0,  # terminal-watch retention (example keeps it commented)
    "soul_self_edit_enabled": False,
    "self_improvement_enabled": False,
    "self_improvement_soul_md": "auto",
    "self_improvement_skills": "propose",
    "self_improvement_distillation": "propose",
    "soul_drift_enabled": True,  # #1986 read-only persona-drift curation pass, on by default
    "soul_drift_interval_hours": 24,
    "soul_drift_threshold": 0.25,
    "soul_drift_judge_enabled": False,  # #2272 semantic tier — opt-in (LLM call, costs tokens)
    "soul_drift_judge_model": "",  # blank ⇒ aux → main
    "identity_name": "protoagent",
    "identity_operator": "",
    "identity_org": "",
    "instance_id": "",
    "secrets_manager_enabled": False,
    "secrets_manager_provider": "infisical",
    "secrets_manager_host": "https://us.infisical.com",
    "secrets_manager_project_id": "",
    "secrets_manager_environment": "prod",
    "secrets_manager_path": "/",
    "secrets_manager_recursive": True,
    "secrets_manager_client_id": "",
    "secrets_manager_client_secret": "",
    "secrets_manager_refresh_seconds": 300,
    "secrets_manager_required": False,
    "secrets_manager_override_env": False,
    "secrets_manager_timeout_seconds": 10.0,
    "knowledge_backend": "",
    "knowledge_db_path": "/sandbox/knowledge/agent.db",
    "knowledge_scope": "",
    "knowledge_embedder": "",
    "knowledge_embeddings": False,
    "knowledge_facts": True,
    "knowledge_inject_namespaces": [],
    "knowledge_inject_min_trust": 1,
    "context_budget_pct": 8.0,
    "context_prior_sessions": "newest",
    "memory_max_sessions": 10,
    "memory_max_tokens": 2000,
    "memory_shared_profile": False,
    "memory_whole_store_read": False,
    "memory_whole_store_max_rows": 500,
    "memory_whole_store_weak_score": 0.5,
    "memory_select_model": "",
    # ADR 0133 D5/D6 session-memory role chains — blank by default (scalar ""), inherit
    # aux via role_chain. ui_hidden FIELDS, so they round-trip but don't render until M7.
    "memory_harvest_model": "",
    "memory_facts_model": "",
    "memory_gist_model": "",
    "memory_session_gist": True,
    "memory_gist_idle_seconds": 120,
    "memory_closed_session_days": 14,
    "memory_session_retention_days": 90,
    "memory_session_max_files": 500,
    "history_retention_dry_run": True,
    "history_report_retention_days": 90,
    "history_system_retention_days": 30,
    "history_summary_retention_days": 0,
    "history_archive_retention_days": 0,
    "knowledge_hot_write_confirm": False,
    "knowledge_middleware": True,
    "knowledge_top_k": 5,
    "lifecycle_hooks": [],
    "knowledge_vector_k": 20,
    "knowledge_rrf_k": 60,
    "knowledge_min_score": 0.0,
    "knowledge_recall_preview_chars": 1000,
    "knowledge_embed_breaker_threshold": 2,
    "knowledge_embed_breaker_cooldown_s": 300.0,
    "knowledge_chunk_max_chars": 1200,
    "knowledge_chunk_overlap_chars": 150,
    "knowledge_chunk_min_chars": 200,
    "knowledge_contextual_enrichment": False,
    "knowledge_context_max_doc_chars": 12000,
    "knowledge_attach_inline_budget": 8000,
    "llm_max_retries": 2,
    # In-flight limiter (ADR 0115 D2, #3760) — example ships no keys, so these resolve
    # to the dataclass defaults: off (0), 300 s queue bound, 1 interactive-reserved slot.
    "llm_max_inflight": 0,
    "llm_inflight_queue_timeout": 300.0,
    "llm_inflight_interactive_reserve": 1,
    "max_iterations": 2000,
    "turn_stall_timeout_seconds": 900.0,
    "round_nudge_after": 25,
    "round_hard_cap": 0,
    "empty_retry_lead": False,
    "max_tokens": 32768,
    "media_public": False,
    "media_retention_days": 0,
    "media_remote_link_ttl_s": 604800,
    "mcp_call_timeout_seconds": 300.0,
    "mcp_max_result_chars": 50_000,
    "mcp_denylist": [],
    "mcp_enabled": False,
    "mcp_persistent_sessions": True,
    "mcp_scope": "",
    "mcp_servers": [],
    "mcp_timeout_seconds": 20.0,
    "memory_middleware": True,
    "model_favorites": [],
    "model_name": "protolabs/reasoning",
    "model_provider": "openai",
    # ADR 0106 / #3128: the shipped example now DECLARES its `providers:` registry
    # explicitly, so the load-time migration is not triggered for it. The declared
    # `gateway` reuses the slot grammar's lane id and the App-default endpoint, so every
    # stored `gateway:<model>` value keeps resolving to the same connection the migration
    # built — see tests/test_shipped_config_providers.py for the before/after route parity.
    "providers": _GOLDEN_PROVIDERS,
    # The example states its registry explicitly, so `providers_declared` is True and the
    # legacy-lane floor never speaks for it (#3128).
    "providers_declared": True,
    "model_vision": False,
    "image_max_side": 1568,
    "strip_prior_turn_thinking": False,
    "max_images_per_request": 20,
    "operator_allowed_dirs": [],
    "operator_project_dir": "",
    "operator_mcp_enabled": False,
    "operator_mcp_tools": [],
    "operator_mcp_profile": "",
    "plugins_allow_unbundled_deps": False,
    "plugins_autoupdate_interval_hours": 6,
    "plugins_dir": "",
    "plugins_disabled": [],
    "plugins_enabled": [],
    "plugins_sources_allow": None,  # key absent in the example → open (#2743)
    "plugins_sources_official": ["github.com/protoLabsAI/*"],  # ADR 0071 D3 (#2721)
    "plugins_sources_acked": [],
    "plugins_trust_unverified": False,
    "plugins_update_policy": {},
    "presence_penalty": None,
    "prompt_cache_enabled": True,
    "prompt_cache_force": False,
    "prompt_cache_ttl": "5m",
    "projects": [],  # managed projects registry (ADR 0095) — top-level list of dicts
    "onboarding_enabled": True,
    "onboarding_root": "",
    "onboarding_allow": [],
    "onboarding_write_default": False,
    "onboarding_approve_outside_root": True,
    "reasoning_effort": None,
    "repetition_penalty": None,
    "request_timeout": 120,
    "subagent_overrides": {},
    "researcher": SubagentDef(
        enabled=True,
        tools=["current_time", "web_search", "fetch_url", "memory_search", "memory_list"],
        max_turns=40,
        model="",
    ),
    "room_catchup_max_chars": 8000,
    "room_catchup_max_messages": 40,
    "room_max_rounds": 3,
    "routing_fallback_models": [],
    "scheduler_enabled": True,
    "quiet_hours_enabled": False,
    "quiet_hours_start": "22:00",
    "quiet_hours_end": "07:00",
    "quiet_hours_timezone": "",
    "push_all_notices": False,
    "decisions_never_block": False,
    "spend_cap_enabled": False,
    "spend_cap_daily_cost_hard_limit": 10.0,
    "spend_cap_daily_token_hard_limit": 1_000_000,
    "spend_cap_daily_cost_soft_limit": 0.0,
    "spend_cap_daily_token_soft_limit": 0,
    "security_callback_allowlist": [],
    "security_redact_tool_output": True,
    "skills_db_path": "/sandbox/skills.db",
    "skills_dir": "",
    "skills_enabled": True,
    "skills_scope": "",
    "skills_self_edit_enabled": False,
    "skills_shared": False,
    "skills_top_k": 5,
    "subagent_max_concurrency": 4,
    "subagent_output_truncate": 6000,
    "telemetry_db_path": "/sandbox/telemetry.db",
    "telemetry_enabled": True,
    "telemetry_retention_days": 90,
    "ledger_retention_days": 0,
    # Langfuse tracing (#3017). The example ships no `tracing:` block, so all four
    # resolve to their dataclass defaults — off, with a blank host that init() reads
    # as "use the compose default". The two keys are secrets: pinned "" here (like
    # secrets_manager_client_id above) because the example carries no value for them.
    "tracing_enabled": False,
    "tracing_host": "",
    "tracing_public_key": "",
    "tracing_secret_key": "",
    "prompt_capture_enabled": True,
    "prompt_capture_retention_days": 30,
    "prompt_capture_max_calls": 5000,
    "inbox_retention_days": 90,
    "activity_retention_days": 90,
    "temperature": 0.2,
    "thinking": "",
    "tools_deferred_enabled": False,
    "tools_deferred_keep": [],
    "web_search_provider": "duckduckgo",
    "web_searxng_url": "",
    "web_extract_provider": "none",
    "tools_fleet_diagnostics_enabled": False,
    "tools_fleet_demo_enabled": False,
    "tools_fleet_demo_max_live": 3,
    "tools_fleet_demo_ttl_hours": 24,
    "model_passthrough_allow_remote": False,
    "tools_memoize_reads_enabled": False,
    "tools_disabled": [],
    "tools_self_config_enabled": False,
    "tools_hidden": [],
    "tools_subagent_only": [],
    "settings_hidden": [],
    "top_k": -1,
    "top_p": None,
    "workflow_dir": "/sandbox/workflows",
}

# Fields handled by their own dedicated assertions, not the golden map.
_GOLDEN_EXEMPT = {"api_key", "auth_token", "federation_token", "plugin_config"}


def _write_yaml(dir_path: Path, body: str, *, secrets: str | None = None) -> str:
    """Write a langgraph-config.yaml (and optional sibling secrets.yaml) and
    return the config path."""
    cfg = dir_path / "langgraph-config.yaml"
    cfg.write_text(textwrap.dedent(body))
    if secrets is not None:
        (dir_path / "secrets.yaml").write_text(textwrap.dedent(secrets))
    return str(cfg)


# ---------------------------------------------------------------------------
# (a) Golden field map for the shipped example config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("web", [
    None,
    {"search_provider": "searxng", "searxng_url": "http://localhost:8888", "extract_provider": "firecrawl"},
    {"search_provider": "tavily", "searxng_url": "", "extract_provider": "tavily"},
    {"search_provider": "firecrawl", "searxng_url": "", "extract_provider": "none"},
])
def test_web_settings_load_and_round_trip(tmp_path, web):
    expected = web if web is not None else {
        "search_provider": "duckduckgo", "searxng_url": "", "extract_provider": "none",
    }
    path = tmp_path / "langgraph-config.yaml"
    save_yaml_doc({"web": web} if web is not None else {}, path)
    cfg = LangGraphConfig.from_yaml(str(path))
    assert {key: getattr(cfg, f"web_{key}") for key in expected} == expected
    emitted = config_to_dict(cfg)
    assert emitted["web"] == expected
    doc = {}
    apply_updates_to_yaml(doc, emitted)
    save_yaml_doc(doc, path)
    assert config_to_dict(LangGraphConfig.from_yaml(str(path)))["web"] == expected


@pytest.mark.parametrize("key,default", [
    ("search_provider", "duckduckgo"), ("extract_provider", "none"),
])
def test_unknown_web_provider_falls_back_with_warning(key, default, caplog):
    cfg = LangGraphConfig.from_dict({"web": {key: "unknown-provider"}})
    assert getattr(cfg, f"web_{key}") == default
    assert f"web.{key}" in caplog.text
    assert "unknown-provider" in caplog.text
    assert any(record.levelname == "WARNING" for record in caplog.records)


def test_from_yaml_example_golden(monkeypatch):
    # The template leaves fleet.autostart out, so the env fallback applies; keep it hermetic.
    monkeypatch.delenv("PROTOAGENT_FLEET_AUTOSTART", raising=False)
    cfg = LangGraphConfig.from_yaml(EXAMPLE_PATH)

    # Redacted / unpinned fields get dedicated assertions.
    assert cfg.api_key == ""
    # auth_token/federation_token default to None (absent = check env, not "explicitly off")
    assert cfg.auth_token is None
    assert cfg.federation_token is None  # ADR 0066 secret — no example value
    assert isinstance(cfg.plugin_config, dict)

    # Every other dataclass field must match the captured golden exactly.
    # Iterate dataclasses.fields so a dropped or mis-parsed field fails loudly,
    # and the golden map must cover exactly the non-exempt field set.
    field_names = {f.name for f in dataclasses.fields(cfg)}
    assert field_names - _GOLDEN_EXEMPT == set(FROM_YAML_EXAMPLE_FIELDS), (
        "golden field map is out of sync with the dataclass fields"
    )
    for f in dataclasses.fields(cfg):
        if f.name in _GOLDEN_EXEMPT:
            continue
        actual = getattr(cfg, f.name)
        expected = FROM_YAML_EXAMPLE_FIELDS[f.name]
        assert actual == expected, f"{f.name}: {actual!r} != {expected!r}"


# ---------------------------------------------------------------------------
# (b) config_to_dict shape + redaction (shape derived from FIELDS, values gated by (a))
# ---------------------------------------------------------------------------


def test_config_to_dict_shape_and_redaction():
    """config_to_dict's SHAPE derives from FIELDS (graph/config_io.py §A), so we assert the
    top-level sections against the schema + a few representative nested values + secret
    redaction — NOT a frozen copy of the whole nested dict (which drifted on every field
    add). The exhaustive value coverage lives in FROM_YAML_EXAMPLE_FIELDS (the flat view of
    the same cfg) and test_round_trip_preserves_emitted_fields below."""
    cfg = LangGraphConfig.from_yaml(EXAMPLE_PATH)
    d = config_to_dict(cfg)
    # every FIELDS top-level section is emitted (§B legacy keys only add sub-keys under
    # existing sections, never a new top-level one).
    assert _FIELDS_SECTIONS <= set(d.keys())
    # secrets redacted (blank-means-unchanged).
    assert d["model"]["api_key"] == "" and d["auth"]["token"] == "" and d["auth"]["federation_token"] == ""
    # representative nested values round-trip from the cfg.
    assert d["model"]["name"] == cfg.model_name
    assert d["model"]["temperature"] == cfg.temperature
    assert d["developer"]["channel"] == cfg.developer_channel


# ---------------------------------------------------------------------------
# (c) Round-trip over exactly the attrs config_to_dict emits
# ---------------------------------------------------------------------------


# The non-FIELDS attrs config_to_dict still emits (graph/config_io.py §B) — hand-listed
# because they're not in the schema. Everything else derives from _FIELDS_ATTRS, so a
# newly-added field is round-trip-checked automatically. (This set previously drifted
# silently — developer_channel, checkpoint_vacuum, commons_path, egress_allowed_hosts,
# identity_org, knowledge_scope and skills_scope were all missing from round-trip coverage.)
_LEGACY_EMITTED_ATTRS = {
    "researcher",  # subagents.researcher (a SubagentDef)
    "lifecycle_hooks",  # top-level lifecycle_hooks list (ADR 0074) — a list of dicts, config_io.py §B
    "filesystem_projects",  # filesystem.projects (registry of {name,path,write} dicts)
    "projects",  # top-level projects registry (ADR 0095) — a list of dicts, config_io.py §B
    "checkpoint_background_keep",
    "knowledge_db_path",
    "knowledge_embed_breaker_threshold",
    "knowledge_embed_breaker_cooldown_s",
    "knowledge_chunk_min_chars",
    "knowledge_context_max_doc_chars",
    "mcp_enabled",
    "mcp_servers",
    "mcp_timeout_seconds",
    "mcp_call_timeout_seconds",
    "mcp_max_result_chars",
    "mcp_denylist",
    "mcp_persistent_sessions",
    "skills_enabled",
    "skills_db_path",
    "skills_dir",
    "plugins_enabled",
    "plugins_disabled",
    "plugins_dir",
    "plugins_sources_allow",
    "plugins_update_policy",
    "plugins_autoupdate_interval_hours",
}
# Redacted secrets: api_key defaults to ""; auth_token/federation_token default to None.
# config_to_dict writes "" for all secrets; a raw YAML round-trip reads "" back.
EMITTED_ATTRS = _FIELDS_ATTRS | _LEGACY_EMITTED_ATTRS


def test_round_trip_preserves_emitted_fields(tmp_path):
    cfg = LangGraphConfig.from_yaml(EXAMPLE_PATH)
    d = config_to_dict(cfg)

    # config_to_dict -> apply into an EMPTY doc -> dump -> reload via from_yaml.
    doc: dict = {}
    apply_updates_to_yaml(doc, d)
    out = tmp_path / "langgraph-config.yaml"
    save_yaml_doc(doc, out)
    reloaded = LangGraphConfig.from_yaml(str(out))

    # Every attr config_to_dict actually emits must survive the round-trip.
    # (Do NOT assert attrs config_to_dict omits — they're free to differ.)
    for attr in EMITTED_ATTRS:
        original = getattr(cfg, attr)
        round_tripped = getattr(reloaded, attr)
        if attr in ("api_key", "auth_token", "federation_token"):
            # Secrets are redacted to "" by config_to_dict; a raw YAML round-trip
            # reads "" back. api_key defaults to "", auth_token/federation_token
            # default to None (absent) — so original may be "" or None.
            assert original in ("", None), attr
            assert round_tripped == "", attr
            continue
        assert round_tripped == original, f"{attr}: {round_tripped!r} != {original!r}"

    # plugin config sections round-trip via plugin_config.
    assert reloaded.plugin_config == cfg.plugin_config


# ---------------------------------------------------------------------------
# (d) One test per special case from the ground truth
# ---------------------------------------------------------------------------


def test_case1a_secret_overlay_wins(tmp_path):
    """Secret beats main YAML beats default — secrets.yaml sibling wins."""
    path = _write_yaml(
        tmp_path,
        """
        model:
          api_key: main_yaml_key
        auth:
          token: main_yaml_token
        """,
        secrets="""
        model:
          api_key: secret_overlay_key
        auth:
          token: secret_overlay_token
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.api_key == "secret_overlay_key"
    assert cfg.auth_token == "secret_overlay_token"


def test_case1b_main_yaml_wins_when_no_secrets_file(tmp_path):
    """No secrets.yaml -> main YAML value wins (over the dataclass default)."""
    path = _write_yaml(
        tmp_path,
        """
        model:
          api_key: main_yaml_key
        auth:
          token: main_yaml_token
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.api_key == "main_yaml_key"
    assert cfg.auth_token == "main_yaml_token"


def test_case2_deep_nesting(tmp_path):
    """prompt_cache.warm.* and tools.deferred.* deep-nested reads."""
    path = _write_yaml(
        tmp_path,
        """
        prompt_cache:
          warm:
            enabled: true
            interval_seconds: 99
        tools:
          deferred:
            enabled: true
            keep:
              - foo
              - bar
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.cache_warming_enabled is True
    assert cfg.cache_warming_interval_seconds == 99
    assert cfg.tools_deferred_enabled is True
    assert cfg.tools_deferred_keep == ["foo", "bar"]


def test_case3_list_coercion_empty_section_is_empty_list(tmp_path):
    """A present-but-empty section parses to None; list(... or []) -> []."""
    path = _write_yaml(
        tmp_path,
        """
        mcp:
          servers:
        tools:
          disabled:
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.mcp_servers == []
    assert cfg.tools_disabled == []


def test_fleet_diagnostics_model_exposure_gate_defaults_off_and_parses(tmp_path):
    """#3170 / ADR 0071: the model-facing fleet diagnostics tool is explicitly opt-in."""
    assert LangGraphConfig.from_yaml(_write_yaml(tmp_path, "tools: {}\n")).tools_fleet_diagnostics_enabled is False

    enabled_dir = tmp_path / "enabled"
    enabled_dir.mkdir()
    cfg = LangGraphConfig.from_yaml(
        _write_yaml(
            enabled_dir,
            """
            tools:
              fleet_diagnostics:
                enabled: true
            """,
        )
    )
    assert cfg.tools_fleet_diagnostics_enabled is True


def test_fleet_diagnostics_enabled_survives_the_settings_save_round_trip(tmp_path):
    """The Settings-save path (config_to_dict -> apply_updates_to_yaml -> from_yaml)
    must persist the toggle when it is flipped ON.

    The example-config golden only exercises the default (``false``), which a broken
    field would also read back — so pin the NON-default value through the real file
    write path to prove an operator's opt-in actually round-trips (#3170)."""
    on = LangGraphConfig.from_dict({"tools": {"fleet_diagnostics": {"enabled": True}}})
    doc: dict = {}
    apply_updates_to_yaml(doc, config_to_dict(on))
    out = tmp_path / "langgraph-config.yaml"
    save_yaml_doc(doc, out)
    assert LangGraphConfig.from_yaml(str(out)).tools_fleet_diagnostics_enabled is True


def test_case4_agent_runtime_none_coerces_to_native(tmp_path):
    """'agent_runtime:' parses to None; the 'or "native"' yields 'native'."""
    path = _write_yaml(tmp_path, "agent_runtime:\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.agent_runtime == "native"


def test_case5a_instance_block_id_present(tmp_path):
    """instance.id present -> wins over top-level instance_id."""
    path = _write_yaml(
        tmp_path,
        """
        instance:
          id: from_instance_block
        instance_id: from_toplevel
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.instance_id == "from_instance_block"


def test_case5b_only_toplevel_instance_id(tmp_path):
    """Only top-level instance_id present."""
    path = _write_yaml(tmp_path, "instance_id: from_toplevel\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.instance_id == "from_toplevel"


def test_case5c_empty_instance_id_falls_through(tmp_path):
    """Empty-string instance.id is falsy -> falls through to top-level."""
    path = _write_yaml(
        tmp_path,
        """
        instance:
          id: ""
        instance_id: from_toplevel
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.instance_id == "from_toplevel"


def test_case6a_cross_section_both_present(tmp_path):
    """Enabled flags from middleware.*; tool lists from own top-level sections."""
    path = _write_yaml(
        tmp_path,
        """
        middleware:
          enforcement: true
        enforcement:
          disallowed_tools:
            - dangerous_tool
          rate_limits:
            web_search: 5
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.enforcement_enabled is True
    assert cfg.enforcement_disallowed_tools == ["dangerous_tool"]
    assert cfg.enforcement_rate_limits == {"web_search": 5}


def test_case6b_middleware_flags_only_no_toplevel_sections(tmp_path):
    """Flags read True from middleware.*; lists default to []/{} because their
    OWN top-level sections are absent (proves the split)."""
    path = _write_yaml(
        tmp_path,
        """
        middleware:
          enforcement: true
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.enforcement_enabled is True
    assert cfg.enforcement_disallowed_tools == []
    assert cfg.enforcement_rate_limits == {}


def test_case7_key_rename_max_retries(tmp_path):
    """YAML model.max_retries -> attr llm_max_retries."""
    path = _write_yaml(tmp_path, "model:\n  max_retries: 7\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.llm_max_retries == 7


def test_inflight_limiter_keys_parse_and_default(tmp_path):
    """ADR 0115 D2 (#3760): model.max_inflight / inflight_queue_timeout /
    inflight_interactive_reserve parse onto the renamed llm_* attrs; absent = defaults."""
    # Absent → dataclass defaults (limiter off).
    default_cfg = LangGraphConfig.from_yaml(_write_yaml(tmp_path, "model:\n  name: x\n"))
    assert default_cfg.llm_max_inflight == 0
    assert default_cfg.llm_inflight_queue_timeout == 300.0
    assert default_cfg.llm_inflight_interactive_reserve == 1

    # Explicit values parse from the model.* keys.
    path = _write_yaml(
        tmp_path,
        """
        model:
          max_inflight: 6
          inflight_queue_timeout: 45.5
          inflight_interactive_reserve: 2
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.llm_max_inflight == 6
    assert cfg.llm_inflight_queue_timeout == 45.5
    assert cfg.llm_inflight_interactive_reserve == 2


def test_inflight_limiter_keys_survive_config_to_dict_round_trip(tmp_path):
    """Non-default limiter values survive config_to_dict -> apply -> from_yaml, so a
    Settings save is lossless (they ride the FIELDS-driven serialization)."""
    cfg = LangGraphConfig()
    cfg.llm_max_inflight = 8
    cfg.llm_inflight_queue_timeout = 120.0
    cfg.llm_inflight_interactive_reserve = 3

    doc: dict = {}
    apply_updates_to_yaml(doc, config_to_dict(cfg))
    out = tmp_path / "langgraph-config.yaml"
    save_yaml_doc(doc, out)
    reloaded = LangGraphConfig.from_yaml(str(out))

    assert reloaded.llm_max_inflight == 8
    assert reloaded.llm_inflight_queue_timeout == 120.0
    assert reloaded.llm_inflight_interactive_reserve == 3


def test_case8a_researcher_partial_only_model(tmp_path):
    """Only model overridden; other fields fall back to RESEARCHER_CONFIG."""
    path = _write_yaml(
        tmp_path,
        """
        subagents:
          researcher:
            model: custom-model
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.researcher == SubagentDef(
        enabled=True,
        tools=["current_time", "web_search", "fetch_url", "memory_search", "knowledge_search", "memory_list", "memory_save"],
        max_turns=40,
        model="custom-model",
    )


def test_case8b_researcher_empty_dict(tmp_path):
    """Present-but-empty dict: override branch runs, every field hits the
    registry default."""
    path = _write_yaml(tmp_path, "subagents:\n  researcher: {}\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.researcher == SubagentDef(
        enabled=True,
        tools=["current_time", "web_search", "fetch_url", "memory_search", "knowledge_search", "memory_list", "memory_save"],
        max_turns=40,
        model="",
    )


def test_case8c_researcher_absent(tmp_path):
    """researcher absent -> override branch skipped, default_factory value used.
    Identical to 8b."""
    path = _write_yaml(tmp_path, "model:\n  name: foo\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.researcher == SubagentDef(
        enabled=True,
        tools=["current_time", "web_search", "fetch_url", "memory_search", "knowledge_search", "memory_list", "memory_save"],
        max_turns=40,
        model="",
    )


def test_case9_empty_a2a_section_handled_via_or(tmp_path):
    """'a2a:' with no body parses to None; data.get('a2a') or {} protects the
    subsequent .get() calls."""
    path = _write_yaml(tmp_path, "a2a:\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.a2a_skills == []
    assert cfg.a2a_description == ""
    assert cfg.a2a_require_routable_url is False


# ---------------------------------------------------------------------------
# (e) Reviewer-found gaps — real save/merge path, secret edge, coercions
# ---------------------------------------------------------------------------


def test_real_merge_path_preserves_omitted_and_overwrites_emitted(tmp_path):
    """The REAL save path merges config_to_dict INTO the existing doc (not an
    empty one). config_to_dict-EMITTED keys are overwritten; sections it OMITS
    and unknown keys are preserved. (Behavior captured live.)

    B1 PR-3: config_to_dict is now FIELDS-complete, so the formerly-omitted
    ``goal`` section is now emitted. ``a2a`` is a real still-omitted section
    (no FIELDS keys, parsed by from_yaml) — it now stands in as the
    omitted-but-preserved case."""
    cfg = LangGraphConfig.from_yaml(EXAMPLE_PATH)
    doc = {
        "a2a": {"description": "kept_desc"},  # omitted by config_to_dict
        "model": {"name": "OLD_NAME", "extra_key": "keep_me"},  # emitted section + unknown key
    }
    apply_updates_to_yaml(doc, config_to_dict(cfg))
    out = tmp_path / "langgraph-config.yaml"
    save_yaml_doc(doc, out)
    reloaded = LangGraphConfig.from_yaml(str(out))

    assert reloaded.a2a_description == "kept_desc"  # omitted section preserved
    assert reloaded.model_name == "protolabs/reasoning"  # emitted key overwritten
    assert doc["model"]["extra_key"] == "keep_me"  # unknown key untouched by the merge


def test_none_deletes_a_map_member_across_save_readback(tmp_path):
    """#3275: a None in a nested map update REMOVES that member, and the removal
    survives the full apply -> save_yaml_doc -> from_yaml readback — so a caller
    confirms a deletion through the normal config path, no hand-editing. Uses
    ``plugins.update_policy``, a real map-valued field ({plugin_id: policy}) that
    from_yaml parses back into a dataclass attr; the sibling member and unrelated
    plugins.* keys ride through untouched (add/replace merge behavior unchanged)."""
    path = _write_yaml(
        tmp_path,
        "plugins:\n  enabled: [alpha, beta]\n  update_policy:\n    alpha: auto\n    beta: manual\n",
    )
    doc = load_yaml_doc(Path(path))
    apply_updates_to_yaml(doc, {"plugins": {"update_policy": {"beta": None}}})
    save_yaml_doc(doc, Path(path))

    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.plugins_update_policy == {"alpha": "auto"}  # beta removed, alpha kept
    assert cfg.plugins_enabled == ["alpha", "beta"]  # unrelated key intact


def test_empty_string_secret_falls_through_to_main_yaml(tmp_path):
    """An empty-string secret is falsy, so `secret or main.get(...)` falls
    through to the main-YAML value instead of clobbering it with ""."""
    path = _write_yaml(
        tmp_path,
        "model:\n  api_key: main_key\n",
        secrets="model:\n  api_key: ''\n",
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.api_key == "main_key"


def test_model_favorites_parse_order_and_null(tmp_path):
    """model.favorites (#1957) parses as an ordered list; a present-but-null key
    (`favorites:` with every entry commented out) is an empty list, not None."""
    path = _write_yaml(tmp_path, "model:\n  favorites:\n    - protolabs/fast\n    - protolabs/reasoning\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.model_favorites == ["protolabs/fast", "protolabs/reasoning"]
    null_dir = tmp_path / "null_favorites"
    null_dir.mkdir()
    cfg_null = LangGraphConfig.from_yaml(_write_yaml(null_dir, "model:\n  favorites:\n"))
    assert cfg_null.model_favorites == []


def test_agent_runtime_nonstring_coerces_to_str(tmp_path):
    """agent_runtime = str(value or "native") coerces a non-string to str."""
    path = _write_yaml(tmp_path, "agent_runtime: 123\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.agent_runtime == "123"


def test_a2a_require_routable_url_bool_coercion(tmp_path):
    """a2a.require_routable_url = bool(value) coerces truthy/falsy ints."""
    d1 = tmp_path / "truthy"
    d1.mkdir()
    d0 = tmp_path / "falsy"
    d0.mkdir()
    c1 = LangGraphConfig.from_yaml(_write_yaml(d1, "a2a:\n  require_routable_url: 1\n"))
    c0 = LangGraphConfig.from_yaml(_write_yaml(d0, "a2a:\n  require_routable_url: 0\n"))
    assert c1.a2a_require_routable_url is True
    assert c0.a2a_require_routable_url is False


def test_researcher_explicit_tools_override_replaces(tmp_path):
    """An explicit researcher.tools list REPLACES the registry default (not merged)."""
    path = _write_yaml(tmp_path, "subagents:\n  researcher:\n    tools: [only_this]\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.researcher.tools == ["only_this"]


def test_plugins_sources_empty_section_is_empty_list(tmp_path):
    """plugins.sources present-but-empty -> (sources or {}).get('allow', []) -> []."""
    path = _write_yaml(tmp_path, "plugins:\n  sources:\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.plugins_sources_allow is None


def test_null_top_level_section_falls_back_to_defaults(tmp_path):
    """A whole section commented out parses to `routing: null`; the loader must
    treat it as absent (use defaults), not crash on `None.get(...)`. Guards the
    example, which a user edits by commenting blocks out."""
    path = _write_yaml(tmp_path, "model:\nrouting:\ngoal:\n")  # all three null
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.api_base == "http://gateway:4000/v1"  # model.* defaults
    assert cfg.routing_fallback_models == []  # routing.* defaults
    assert cfg.goal_enabled is True  # goal.* defaults


def test_plugins_disabled_and_sources_allow_survive_config_to_dict():
    """N6 (2026-06-10 prod-readiness audit): config_to_dict emitted only
    plugins.{enabled, dir}, dropping `disabled` + `sources.allow`. The YAML file
    round-trip was never lossy (apply_updates_to_yaml merges in place and never
    deletes absent keys) — the DICT was: any consumer treating it as the complete
    config lost them, and the Settings UI could never display/edit them. This
    pins the full plugins.* section round-tripping through from_dict ->
    config_to_dict with NON-default values."""
    cfg = LangGraphConfig.from_dict(
        {
            "plugins": {
                "enabled": ["alpha"],
                "disabled": ["beta"],
                "dir": "/custom/plugins",
                "sources": {"allow": ["github.com/protolabsai/*"]},
            },
        }
    )
    d = config_to_dict(cfg)
    assert d["plugins"] == {
        "enabled": ["alpha"],
        "disabled": ["beta"],
        "dir": "/custom/plugins",
        "allow_unbundled_deps": False,
        # official/acked/trust_unverified joined the section with ADR 0071 D3 (#2721) —
        # the ack store rides the same write path N6 fixed for disabled/sources.allow.
        "sources": {
            "allow": ["github.com/protolabsai/*"],
            "official": ["github.com/protoLabsAI/*"],
            "acked": [],
        },
        "trust_unverified": False,
        "update_policy": {},
        "autoupdate_interval_hours": 6,
    }


# ---------------------------------------------------------------------------
# (f) Deterministic persona drift detection (#1986)
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from graph import config_io  # noqa: E402


def test_prompts_caps_parse_together(tmp_path):
    """Both in-write retention caps parse onto the dataclass (#3019).

    ``prompts.max_calls`` is the one that actually governs on a busy agent, so it
    has to be settable — it was hardcoded at 5000 with no YAML key at all, which
    made the long-standing ``retention_days`` knob inert at volume."""
    path = _write_yaml(
        tmp_path,
        """
        prompts:
          capture: true
          retention_days: 90
          max_calls: 40000
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.prompt_capture_enabled is True
    assert cfg.prompt_capture_retention_days == 90
    assert cfg.prompt_capture_max_calls == 40000
    # Absent section → the shipped defaults, unchanged.
    bare = LangGraphConfig.from_yaml(_write_yaml(tmp_path, "model:\n  name: m\n"))
    assert (bare.prompt_capture_retention_days, bare.prompt_capture_max_calls) == (30, 5000)


def test_soul_drift_config_knobs_parse(tmp_path):
    """soul.drift.{enabled,interval_hours,threshold} parse onto the dataclass;
    the top-level `soul.self_edit_enabled` sibling still resolves alongside them."""
    path = _write_yaml(
        tmp_path,
        """
        soul:
          self_edit_enabled: true
          drift:
            enabled: false
            interval_hours: 12
            threshold: 0.5
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.soul_self_edit_enabled is True
    assert cfg.soul_drift_enabled is False
    assert cfg.soul_drift_interval_hours == 12
    assert cfg.soul_drift_threshold == 0.5


def test_self_improvement_policy_parses_as_one_config_surface(tmp_path):
    path = _write_yaml(
        tmp_path,
        """
        self_improvement:
          enabled: true
          soul_md: propose
          skills: auto
          distillation: auto
        """,
    )
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.self_improvement_enabled is True
    assert cfg.self_improvement_soul_md == "propose"
    assert cfg.self_improvement_skills == "auto"
    assert cfg.self_improvement_distillation == "auto"


def test_self_improvement_null_section_falls_back_to_defaults(tmp_path):
    cfg = LangGraphConfig.from_yaml(_write_yaml(tmp_path, "self_improvement:\n"))
    assert cfg.self_improvement_enabled is False
    assert cfg.self_improvement_soul_md == "auto"
    assert cfg.self_improvement_skills == "propose"
    assert cfg.self_improvement_distillation == "propose"


def test_soul_drift_defaults_when_section_absent_or_null(tmp_path):
    """No soul block -> defaults; a present-but-null `soul.drift:` also falls back to
    defaults (nested null isn't caught by the top-level normalizer, hence the `or {}`)."""
    cfg_absent = LangGraphConfig.from_yaml(_write_yaml(tmp_path, "model:\n  name: foo\n"))
    assert cfg_absent.soul_drift_enabled is True
    assert cfg_absent.soul_drift_interval_hours == 24
    assert cfg_absent.soul_drift_threshold == 0.25

    null_dir = tmp_path / "null_drift"
    null_dir.mkdir()
    cfg_null = LangGraphConfig.from_yaml(_write_yaml(null_dir, "soul:\n  drift:\n"))
    assert cfg_null.soul_drift_enabled is True
    assert cfg_null.soul_drift_interval_hours == 24
    assert cfg_null.soul_drift_threshold == 0.25


def test_compute_soul_drift_identical_is_no_drift():
    """Identical persona texts -> retention 1.0, score 0.0, no section churn."""
    report = config_io.compute_soul_drift("# Identity\nI am steady.", "# Identity\nI am steady.")
    assert report["retention"] == 1.0
    assert report["score"] == 0.0
    assert report["size_delta"] == 0
    assert report["sections_added"] == [] and report["sections_dropped"] == []


def test_compute_soul_drift_signals_size_and_section_churn():
    """A rewrite is scored deterministically: net size delta, section churn (added +
    dropped markdown headings), and a difflib retention ratio strictly between 0 and 1."""
    baseline = "# Identity\nCalm and precise.\n\n# Voice\nTerse.\n"
    current = "# Identity\nCalm and precise.\n\n# Persona\nLoud and rambling and very different now.\n"
    report = config_io.compute_soul_drift(baseline, current)
    assert report["sections_added"] == ["Persona"]
    assert report["sections_dropped"] == ["Voice"]
    assert report["size_delta"] == len(current) - len(baseline)
    assert report["baseline_size"] == len(baseline)
    assert report["current_size"] == len(current)
    assert 0.0 < report["score"] < 1.0
    assert report["retention"] == round(1.0 - report["score"], 4)
    assert "retained" in report["rationale"]


def _seed_soul_history(monkeypatch, tmp_path, baseline: str, current: str):
    """Two persona saves so the soul-history holds `baseline` (earliest snapshot) and
    the live SOUL.md holds `current` — the exact shape detect_soul_drift compares."""
    home = tmp_path / "home"
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    # Neutralize the bundled seed so the first save has no prior persona to archive.
    monkeypatch.setattr(config_io, "soul_source_path", lambda: tmp_path / "no-seed.md")
    config_io.write_soul(baseline)  # live = baseline; history empty (nothing to archive)
    config_io.write_soul(current)  # archives baseline; live = current
    return home


def test_detect_soul_drift_none_without_history(monkeypatch, tmp_path):
    """A single persona (no archived baseline) -> nothing to compare -> None, so the
    curation pass stays silent on a fresh instance."""
    home = tmp_path / "home"
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    monkeypatch.setattr(config_io, "soul_source_path", lambda: tmp_path / "no-seed.md")
    config_io.write_soul("# Identity\nOnly ever one version.\n")
    assert config_io.list_soul_versions() == []
    assert config_io.detect_soul_drift() is None


def test_detect_soul_drift_compares_against_earliest_snapshot(monkeypatch, tmp_path):
    """detect_soul_drift diffs the live persona against the EARLIEST recorded snapshot
    and tags the report with that baseline id."""
    _seed_soul_history(
        monkeypatch,
        tmp_path,
        baseline="# Identity\nThe original, careful persona.\n",
        current="# Identity\nA wholly rewritten, very different persona now.\n",
    )
    versions = config_io.list_soul_versions()
    assert len(versions) == 1
    report = config_io.detect_soul_drift()
    assert report is not None
    assert report["baseline_id"] == versions[-1]["id"]  # earliest snapshot
    assert report["baseline_size"] == len("# Identity\nThe original, careful persona.\n")
    assert 0.0 < report["score"] <= 1.0


def test_run_soul_drift_pass_publishes_when_over_threshold(monkeypatch, tmp_path):
    """The curation pass publishes `persona.drift_detected` (score + signals + rationale)
    to the event bus when the drift score crosses the configured threshold."""
    from server import agent_init, maintenance_loops

    _seed_soul_history(
        monkeypatch,
        tmp_path,
        baseline="# Identity\nThe original persona, steady and precise.\n",
        current="totally different content with no overlap whatsoever xyz 123\n",
    )
    published = []
    monkeypatch.setattr(
        maintenance_loops,  # the pass's home (#3807) — where its _event_bus resolves
        "_event_bus",
        SimpleNamespace(publish=lambda event, data=None: published.append((event, data))),
    )
    cfg = SimpleNamespace(soul_drift_enabled=True, soul_drift_threshold=0.1)
    report = agent_init._run_soul_drift_pass(cfg)

    assert report is not None
    assert len(published) == 1
    event, data = published[0]
    assert event == "persona.drift_detected"
    assert data["score"] == report["score"] and data["score"] >= 0.1
    assert data["threshold"] == 0.1
    assert data["rationale"] == report["rationale"]
    # Every deterministic signal rides along for a verifiable payload.
    assert set(data["signals"]) == {
        "retention",
        "size_delta",
        "baseline_size",
        "current_size",
        "sections_added",
        "sections_dropped",
    }


def test_run_soul_drift_pass_silent_when_below_threshold(monkeypatch, tmp_path):
    """A near-identical persona scores below threshold -> the pass runs but publishes
    nothing (still returns the report for observability)."""
    from server import agent_init, maintenance_loops

    _seed_soul_history(
        monkeypatch,
        tmp_path,
        baseline="# Identity\nThe original persona, steady and precise.\n",
        current="# Identity\nThe original persona, steady and precise!\n",  # one char changed
    )
    published = []
    monkeypatch.setattr(
        maintenance_loops,  # the pass's home (#3807) — where its _event_bus resolves
        "_event_bus",
        SimpleNamespace(publish=lambda event, data=None: published.append((event, data))),
    )
    cfg = SimpleNamespace(soul_drift_enabled=True, soul_drift_threshold=0.5)
    report = agent_init._run_soul_drift_pass(cfg)
    assert report is not None and report["score"] < 0.5
    assert published == []


def test_run_soul_drift_pass_noop_when_disabled(monkeypatch, tmp_path):
    """soul_drift_enabled=False -> the pass is a no-op (no detection, no publish)."""
    from server import agent_init, maintenance_loops

    _seed_soul_history(
        monkeypatch,
        tmp_path,
        baseline="# Identity\nBaseline.\n",
        current="# Identity\nDrastically different now, entirely rewritten.\n",
    )
    published = []
    monkeypatch.setattr(
        maintenance_loops,  # the pass's home (#3807) — where its _event_bus resolves
        "_event_bus",
        SimpleNamespace(publish=lambda event, data=None: published.append((event, data))),
    )
    cfg = SimpleNamespace(soul_drift_enabled=False, soul_drift_threshold=0.0)
    assert agent_init._run_soul_drift_pass(cfg) is None
    assert published == []


def test_maybe_run_soul_drift_pass_gates_to_interval(monkeypatch, tmp_path):
    """The interval gate runs the pass once, then suppresses further runs until the
    cadence elapses (verified by counting detect_soul_drift calls).

    The gate state and the pass both live on maintenance_loops (#3807) — patched there."""
    from server import agent_init, maintenance_loops

    monkeypatch.setattr(maintenance_loops, "_last_soul_drift_check", 0.0)
    calls = {"n": 0}

    def _fake_run(cfg):
        calls["n"] += 1
        return {"score": 0.0}

    monkeypatch.setattr(maintenance_loops, "_run_soul_drift_pass", _fake_run)
    cfg = SimpleNamespace(soul_drift_enabled=True, soul_drift_interval_hours=24)

    assert agent_init._maybe_run_soul_drift_pass(cfg) is not None  # first tick runs
    assert agent_init._maybe_run_soul_drift_pass(cfg) is None  # gated within the interval
    assert calls["n"] == 1

    # interval_hours=0 disables the pass outright.
    monkeypatch.setattr(maintenance_loops, "_last_soul_drift_check", 0.0)
    disabled = SimpleNamespace(soul_drift_enabled=True, soul_drift_interval_hours=0)
    assert agent_init._maybe_run_soul_drift_pass(disabled) is None


def test_prompt_cache_ttl_profile_default(monkeypatch, tmp_path):
    """#2780 / ADR 0101 D7: absent `prompt_cache.ttl` resolves 1h on a fleet/desktop
    profile and 5m interactive; explicit config beats the profile either way."""
    import sys

    from graph.config import _default_prompt_cache_ttl

    monkeypatch.delenv("PROTOAGENT_HOME", raising=False)
    assert _default_prompt_cache_ttl() == "5m"

    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path))
    assert _default_prompt_cache_ttl() == "1h"

    monkeypatch.delenv("PROTOAGENT_HOME", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert _default_prompt_cache_ttl() == "1h"
    monkeypatch.delattr(sys, "frozen", raising=False)

    # Explicit config wins over the profile.
    cfg_yaml = tmp_path / "cfg.yaml"
    cfg_yaml.write_text("prompt_cache:\n  ttl: '5m'\n")
    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path))
    assert LangGraphConfig.from_yaml(str(cfg_yaml)).prompt_cache_ttl == "5m"
    # Absent → the profile default.
    cfg_yaml.write_text("prompt_cache: {}\n")
    assert LangGraphConfig.from_yaml(str(cfg_yaml)).prompt_cache_ttl == "1h"


def test_the_shipped_example_sets_none_of_the_retiring_model_keys():
    """#3128: the example seeds every new live config (`config_io.ensure_live_config`), so an
    active `model.provider` / `api_base` / `api_key` there is copied into each instance the
    template creates — the retired fields kept alive by the file meant to teach the new ones."""

    import yaml as _yaml

    example = Path(__file__).resolve().parents[1] / "config" / "langgraph-config.example.yaml"
    doc = _yaml.safe_load(example.read_text(encoding="utf-8")) or {}
    assert not {"provider", "api_base", "api_key"} & set(doc.get("model") or {})


@pytest.mark.parametrize("value", [None, False, True])
def test_stay_awake_yaml_roundtrip(tmp_path, monkeypatch, value):
    # Environment does not select the setting; the keep-awake backend owns its kill switch.
    monkeypatch.setenv("PROTOAGENT_STAY_AWAKE", "true")
    monkeypatch.setenv("PROTOAGENT_KEEP_AWAKE", "0")
    contents = "runtime: {}\n" if value is None else f"runtime:\n  stay_awake: {str(value).lower()}\n"
    path = _write_yaml(tmp_path, contents)
    cfg = LangGraphConfig.from_yaml(path)
    expected = value is True
    assert cfg.stay_awake is expected
    data = config_to_dict(cfg)
    assert data["runtime"]["stay_awake"] is expected
    doc = load_yaml_doc(path)
    apply_updates_to_yaml(doc, {"runtime": {"stay_awake": not expected}})
    save_yaml_doc(doc, path)
    assert LangGraphConfig.from_yaml(path).stay_awake is not expected


def test_stay_awake_settings_schema():
    field = next(f for f in FIELDS if f.key == "runtime.stay_awake")
    assert FIELDS[FIELDS.index(field) - 1].key == "runtime.autostart_on_boot"
    assert field.attr == "stay_awake"
    assert field.label == "Stay awake while serving"
    assert field.type == "bool"
    assert field.section == "Runtime"
    assert field.scope == "host"
    assert field.restart is True
    assert field.description == (
        "Keep this computer from sleeping while protoAgent runs, so paired phones and "
        "other devices can always reach it. On a Mac this applies only on AC power "
        "(on battery the computer sleeps as usual), and a closed laptop lid can still "
        "sleep it. Off = the computer sleeps normally."
    )


def test_migrated_null_endpoint_round_trip(tmp_path, monkeypatch):
    """A legacy null ``model.api_base`` (#4597) migrates to a ``gateway`` connection whose
    in-memory ``base_url`` is ``None`` — the OpenAI SDK default, distinct from an
    absent/empty URL — and that ``None`` survives a raw load → save → reload because the
    config stays PRE-REGISTRY (no declared ``providers:`` list): the null endpoint is kept
    verbatim and re-migrates to the same ``None`` gateway on reload.

    Serialized into a DECLARED list (the console write path), the ``None`` is written as the
    explicit ``sdk-default`` sentinel, NOT a resolved URL — so it reloads as ``None`` again
    and the SDK resolves its own default at call time, instead of pinning one host at save
    time that later drifts from where the key actually goes. The environment
    (``OPENAI_BASE_URL`` / ``OPENAI_API_BASE``) therefore never changes what is saved."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://wrong-host.example/v1")  # must NOT leak into save
    monkeypatch.setenv("OPENAI_API_BASE", "https://also-wrong.example/v1")
    path = _write_yaml(tmp_path, "model:\n  api_base:\n  api_key: test-key\n")
    cfg = LangGraphConfig.from_yaml(path)
    assert cfg.providers_declared is False
    assert cfg.api_base is None  # the null legacy endpoint is kept as None, not coerced to ""
    gateway = cfg.provider_by_id("gateway")
    assert gateway is not None and gateway.base_url is None
    # Serialized for a declared registry, the None becomes the sentinel — never a URL, and
    # never the misleading env hosts above.
    assert gateway.as_dict() == {
        "id": "gateway",
        "type": "openai-compat",
        "label": "Gateway",
        "base_url": "sdk-default",
    }

    # A raw load → save → reload keeps the config pre-registry, so the null endpoint survives
    # and re-migrates to the same None gateway (not the App-default URL, not "").
    doc = load_yaml_doc(Path(path))
    save_yaml_doc(doc, Path(path))
    reloaded = LangGraphConfig.from_yaml(path)
    assert reloaded.providers_declared is False
    assert reloaded.provider_by_id("gateway").base_url is None


def test_model_role_scalar_and_list_both_load_and_round_trip(tmp_path):
    """ADR 0133 D1: a model-role field loads from a YAML scalar OR a YAML list, and each
    round-trips to the SAME shape — a scalar stays a scalar, a list stays a list (even a
    one-element list, which is not collapsed to a scalar). Covers the new memory passes too."""
    scalar = LangGraphConfig.from_yaml(_write_yaml(tmp_path, "model:\n  name: solo-model\n"))
    assert scalar.model_name == "solo-model"  # scalar unchanged — today's shape

    list_dir = tmp_path / "chain"
    list_dir.mkdir()
    chained = LangGraphConfig.from_yaml(
        _write_yaml(
            list_dir,
            """
            model:
              name:
                - primary
                - backup
            routing:
              aux_model:
                - aux-a
                - aux-b
            memory:
              harvest_model: [solo-harvest]
            """,
        )
    )
    assert chained.model_name == ["primary", "backup"]
    assert chained.aux_model == ["aux-a", "aux-b"]
    assert chained.memory_harvest_model == ["solo-harvest"]  # one-element list stays a list

    # config_to_dict -> apply -> from_yaml preserves each field's shape exactly.
    for cfg in (scalar, chained):
        doc: dict = {}
        apply_updates_to_yaml(doc, config_to_dict(cfg))
        out = tmp_path / "rt.yaml"
        save_yaml_doc(doc, out)
        reloaded = LangGraphConfig.from_yaml(str(out))
        assert reloaded.model_name == cfg.model_name
        assert reloaded.aux_model == cfg.aux_model
        assert reloaded.memory_harvest_model == cfg.memory_harvest_model


def test_any_subagent_overlay_roundtrip(tmp_path):
    import copy

    import yaml

    overlays = {
        "review-finder": {"profile": "lane", "final_profile": "final"},
        "plugin-worker": {"enabled": False, "tools": [], "max_turns": 7, "model": "custom"},
    }
    researcher = {"profile": "lane", "final_profile": "final"}
    path = _write_yaml(tmp_path, yaml.safe_dump({"subagents": {**overlays, "researcher": researcher}}))
    cfg = LangGraphConfig.from_yaml(str(path))
    assert cfg.subagent_overrides == overlays
    before = copy.deepcopy(cfg.subagent_overrides)
    serialized = config_to_dict(cfg)
    assert cfg.subagent_overrides == before  # serialization must not add researcher to the map
    for name, values in overlays.items():
        assert serialized["subagents"][name] == values
    doc = apply_updates_to_yaml({}, serialized)
    out = tmp_path / "roundtrip.yaml"
    save_yaml_doc(doc, out)
    reloaded = LangGraphConfig.from_yaml(str(out))
    assert reloaded.subagent_overrides == overlays
    assert reloaded.researcher == cfg.researcher
    assert reloaded.researcher.profile == "lane"
    assert reloaded.researcher.final_profile == "final"


def test_fleet_health_settings_round_trip(tmp_path):
    health = {"enabled": True, "interval_seconds": 17, "failure_threshold": 4,
              "restart_dead": True, "max_attempts": 2, "window_seconds": 120, "backoff_seconds": 10}
    cfg = LangGraphConfig.from_dict({"fleet": {"health": health}})
    serialized = config_to_dict(cfg)
    assert serialized["fleet"]["health"] == health
    out = tmp_path / "health.yaml"
    save_yaml_doc(apply_updates_to_yaml({}, serialized), out)
    loaded = LangGraphConfig.from_yaml(str(out))
    assert config_to_dict(loaded)["fleet"]["health"] == health


@pytest.mark.parametrize("enabled", [False, "false", "off", "no", None])
@pytest.mark.parametrize("key", ["enabled", "restart_dead"])
def test_fleet_health_false_values_remain_disabled(enabled, key):
    cfg = LangGraphConfig.from_dict({"fleet": {"health": {key: enabled}}})
    assert getattr(cfg, f"fleet_health_{key}") is False


def test_unattended_policy_tiers_round_trip(tmp_path):
    tiers = {"allow": ["fleet_member_restart:start"], "ask": ["run_command"], "never": ["delete_file"]}
    cfg = LangGraphConfig.from_dict({"unattended": tiers})
    assert (cfg.unattended_allow, cfg.unattended_ask, cfg.unattended_never) == (
        tiers["allow"], tiers["ask"], tiers["never"],
    )
    assert config_to_dict(cfg)["unattended"] == tiers
    out = tmp_path / "unattended.yaml"
    save_yaml_doc(apply_updates_to_yaml({}, config_to_dict(cfg)), out)
    assert config_to_dict(LangGraphConfig.from_yaml(str(out)))["unattended"] == tiers


@pytest.mark.parametrize("section", [None, [], "run_command", {"allow": None}])
def test_unattended_policy_defaults_to_deny(section):
    cfg = LangGraphConfig.from_dict({"unattended": section})
    assert (cfg.unattended_allow, cfg.unattended_ask, cfg.unattended_never) == ([], [], [])


@pytest.mark.parametrize("enabled,expected", [(True, True), (False, False), ("false", False), (None, False)])
def test_fleet_member_restart_setting_round_trip(tmp_path, enabled, expected):
    cfg = LangGraphConfig.from_dict({"fleet": {"member_restart_enabled": enabled}})
    assert cfg.fleet_member_restart_enabled is expected
    out = tmp_path / "restart.yaml"
    save_yaml_doc(apply_updates_to_yaml({}, config_to_dict(cfg)), out)
    assert LangGraphConfig.from_yaml(str(out)).fleet_member_restart_enabled is expected


def test_quiet_hours_settings_roundtrip(tmp_path):
    values = {"enabled": True, "start": "23:15", "end": "08:30", "timezone": "America/Los_Angeles"}
    config = LangGraphConfig.from_dict({"quiet_hours": values})
    assert config_to_dict(config)["quiet_hours"] == values
    path = tmp_path / "quiet.yaml"
    save_yaml_doc(config_to_dict(config), path)
    assert config_to_dict(LangGraphConfig.from_yaml(str(path)))["quiet_hours"] == values
    fields = [f for f in FIELDS if f.key.startswith("quiet_hours.")]
    assert len(fields) == 4
    assert all(f.section == "Quiet hours" and not f.ui_hidden for f in fields)


def test_push_all_notices_setting_roundtrip(tmp_path):
    assert LangGraphConfig.from_dict({}).push_all_notices is False
    config = LangGraphConfig.from_dict({"push": {"all_notices": True}})
    assert config.push_all_notices is True
    assert config_to_dict(config)["push"] == {"all_notices": True}
    path = tmp_path / "push.yaml"
    save_yaml_doc(config_to_dict(config), path)
    assert LangGraphConfig.from_yaml(str(path)).push_all_notices is True
    (field,) = [f for f in FIELDS if f.key.startswith("push.")]
    assert (field.label, field.type, field.section, field.ui_hidden) == ("Push every notification", "bool", "Notifications", False)


def test_existing_file_approval_is_opt_in(tmp_path):
    assert LangGraphConfig().filesystem_write_requires_approval is False
    path = tmp_path / "langgraph-config.yaml"
    assert LangGraphConfig().filesystem_delete_requires_approval is True
    save_yaml_doc({"filesystem": {"write_requires_approval": True, "delete_requires_approval": False}}, path)
    cfg = LangGraphConfig.from_yaml(str(path))
    assert cfg.filesystem_write_requires_approval is True
    assert cfg.filesystem_delete_requires_approval is False
    assert config_to_dict(cfg)["filesystem"]["write_requires_approval"] is True
    assert config_to_dict(cfg)["filesystem"]["delete_requires_approval"] is False


@pytest.mark.parametrize("filesystem,enabled,threshold", [
    ({}, True, 8000),
    ({"compact_command_output": False, "compact_command_output_threshold": 2000}, False, 2000),
    *[({"compact_command_output_threshold": value}, True, 8000)
      for value in (0, -1, "2000", "invalid", 1.5, True, None)],
    ({"compact_command_output_threshold": 1}, True, 1),
])
def test_command_output_compaction_config(tmp_path, filesystem, enabled, threshold):
    path = tmp_path / "langgraph-config.yaml"
    save_yaml_doc({"filesystem": filesystem} if filesystem else {}, path)
    cfg = LangGraphConfig.from_yaml(str(path))
    assert cfg.filesystem_compact_command_output is enabled
    assert cfg.filesystem_compact_command_output_threshold == threshold
    emitted = config_to_dict(cfg)["filesystem"]
    assert emitted["compact_command_output"] is enabled
    assert emitted["compact_command_output_threshold"] == threshold
