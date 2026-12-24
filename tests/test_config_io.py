"""Tests for graph/config_io.py — the plumbing behind the live-edit drawer.

Critical invariants:

- YAML round-trip preserves unknown top-level sections (forks add
  these; silently dropping them on save would be a footgun).
- ``apply_updates_to_yaml`` mutates only the keys you pass and leaves
  siblings alone.
- ``validate_config_dict`` catches range / type errors before disk
  writes.
- ``read_soul`` / ``write_soul`` handles the dual-location contract
  (/sandbox/SOUL.md as runtime, config/SOUL.md as source).
- ``list_gateway_models`` returns a readable error message rather
  than raising — the UI shows this string directly.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from graph.settings_schema import FIELDS
from tests.privacy_asserts import assert_owner_only

import httpx
import pytest

pytestmark = pytest.mark.platform_sensitive


# ── YAML round-trip ──────────────────────────────────────────────────────────


def test_yaml_round_trip_preserves_unknown_keys(tmp_path: Path) -> None:
    """Forks add custom top-level sections (the shipped YAML already
    has ``memory`` and ``skills`` that the dataclass doesn't model).
    Round-tripping through load_yaml_doc + save_yaml_doc must leave
    them intact."""
    from graph import config_io

    yaml_path = tmp_path / "langgraph-config.yaml"
    yaml_path.write_text(
        "model:\n"
        "  name: test-model\n"
        "  temperature: 0.5\n"
        "memory:\n"
        "  path: /custom/memory\n"
        "  max_sessions: 42\n"
        "custom_section:\n"
        "  arbitrary_key: arbitrary_value\n"
    )

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.save_yaml_doc(doc, yaml_path)

    reloaded = config_io.load_yaml_doc(yaml_path)
    assert reloaded["memory"]["path"] == "/custom/memory"
    assert reloaded["memory"]["max_sessions"] == 42
    assert reloaded["custom_section"]["arbitrary_key"] == "arbitrary_value"


def test_apply_updates_merges_shallowly(tmp_path: Path) -> None:
    """Updating model.temperature must NOT clobber model.name or
    other model.* fields."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("model:\n  name: original-model\n  temperature: 0.1\n  api_base: http://original\n")

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"model": {"temperature": 0.9}})
    config_io.save_yaml_doc(doc, yaml_path)

    reloaded = config_io.load_yaml_doc(yaml_path)
    assert reloaded["model"]["name"] == "original-model"
    assert reloaded["model"]["api_base"] == "http://original"
    assert reloaded["model"]["temperature"] == 0.9


def test_apply_updates_adds_missing_sections(tmp_path: Path) -> None:
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("model:\n  name: x\n")
    doc = config_io.load_yaml_doc(yaml_path)

    config_io.apply_updates_to_yaml(
        doc,
        {"middleware": {"audit": True, "memory": False}},
    )

    assert doc["middleware"]["audit"] is True
    assert doc["middleware"]["memory"] is False
    assert doc["model"]["name"] == "x"


def test_apply_updates_nested_researcher(tmp_path: Path) -> None:
    """subagents.researcher.tools is a list, subagents.researcher.enabled
    is a bool — both must land in the right nested slot."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("subagents:\n  researcher:\n    enabled: false\n")
    doc = config_io.load_yaml_doc(yaml_path)

    config_io.apply_updates_to_yaml(
        doc,
        {"subagents": {"researcher": {"enabled": True, "tools": ["current_time", "calculator"]}}},
    )

    assert doc["subagents"]["researcher"]["enabled"] is True
    assert list(doc["subagents"]["researcher"]["tools"]) == ["current_time", "calculator"]


# ── apply_updates_to_yaml: the None deletion sentinel (#3275) ────────────────
# Merge-only updates cannot express "remove this map member", so a map-valued
# section (project_board.projects, a plugin config map, delegates) kept a deleted
# key forever. An update value of None now DELETES that nested key rather than
# writing `null` — the third lifecycle op (removal) alongside add/replace.


def test_apply_updates_deletes_nested_map_key_via_none(tmp_path: Path) -> None:
    """r2: submitting the surviving map with a removed member set to None drops ONLY
    that member; sibling projects, surrounding unknown keys, comments and order all
    survive the save/reload round-trip."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text(
        "# operator's own note\n"
        "project_board:\n"
        "  # which repos the board drives\n"
        "  projects:\n"
        "    keep:\n"
        "      repo: org/keep\n"
        "    gone:\n"
        "      repo: org/gone\n"
        "  poll_seconds: 30\n"  # unknown sibling under the same section
        "fork_only_section:\n"
        "  keep: me\n"
    )

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"project_board": {"projects": {"gone": None}}})
    config_io.save_yaml_doc(doc, yaml_path)

    reloaded = config_io.load_yaml_doc(yaml_path)
    projects = reloaded["project_board"]["projects"]
    assert "gone" not in projects  # removed
    assert dict(projects["keep"]) == {"repo": "org/keep"}  # sibling untouched
    assert list(projects.keys()) == ["keep"]  # order preserved
    assert reloaded["project_board"]["poll_seconds"] == 30  # unknown sibling kept
    assert reloaded["fork_only_section"]["keep"] == "me"  # unknown top-level section kept
    if config_io._HAS_RUAMEL:  # comment preservation is ruamel-only, as elsewhere
        assert "operator's own note" in yaml_path.read_text()


def test_apply_updates_deletes_from_an_independent_map_section(tmp_path: Path) -> None:
    """r4: the behavior is generic, not project_board-specific. plugins.update_policy
    is a genuine map ({plugin_id: policy}); a None drops one plugin's entry and leaves
    the rest of the map — and unrelated plugins.* keys — intact."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text(
        "plugins:\n  enabled:\n    - alpha\n    - beta\n  update_policy:\n    alpha: auto\n    beta: manual\n"
    )

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"plugins": {"update_policy": {"beta": None}}})

    assert "beta" not in doc["plugins"]["update_policy"]
    assert doc["plugins"]["update_policy"]["alpha"] == "auto"  # sibling map member kept
    assert list(doc["plugins"]["enabled"]) == ["alpha", "beta"]  # unrelated key untouched


def test_apply_updates_deletes_at_more_than_one_nesting_depth(tmp_path: Path) -> None:
    """r1: the sentinel is not pinned to a single depth. In one call a section member
    one level deep (delegates.acme) and a map member two levels deep (delegates.beta.slow)
    are both removed by a None — each leaving its own siblings intact, while the
    non-None sibling map (delegates.beta) merges rather than being clobbered."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text(
        "delegates:\n  acme:\n    url: http://acme\n  beta:\n    fast: http://fast\n    slow: http://slow\n"
    )

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"delegates": {"acme": None, "beta": {"slow": None}}})

    assert "acme" not in doc["delegates"]  # removed one level deep
    assert "slow" not in doc["delegates"]["beta"]  # removed two levels deep
    assert doc["delegates"]["beta"]["fast"] == "http://fast"  # its sibling survives


def test_apply_updates_leaf_dict_replaces_not_deep_merges(tmp_path: Path) -> None:
    """r3: a non-None dict at the innermost merged depth REPLACES the stored mapping
    rather than deep-merging into it — a submitted map member with `branch` omitted
    drops `branch`. Deep-merging here would strand omitted members in the YAML forever
    (the very bug this card fixes), so the long-standing fixed-depth leaf assignment
    must stay a replacement; deletion is expressed only by the None sentinel."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("project_board:\n  projects:\n    acme:\n      repo: org/old\n      branch: main\n")

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"project_board": {"projects": {"acme": {"repo": "org/new"}}}})

    acme = doc["project_board"]["projects"]["acme"]
    assert acme["repo"] == "org/new"  # replaced value written
    assert "branch" not in acme  # omitted member dropped, not deep-merged back


def test_apply_updates_delete_of_absent_key_is_idempotent(tmp_path: Path) -> None:
    """Removing a key that isn't there is a no-op, not an error — reset is idempotent."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("project_board:\n  projects:\n    keep:\n      repo: org/keep\n")

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"project_board": {"projects": {"never_existed": None}}})

    assert dict(doc["project_board"]["projects"]["keep"]) == {"repo": "org/keep"}
    assert "never_existed" not in doc["project_board"]["projects"]


def test_apply_updates_none_does_not_delete_falsy_scalars(tmp_path: Path) -> None:
    """r5: None is the ONLY deletion sentinel. Nested falsy REAL values (False / 0 /
    "") are written, never mistaken for a removal — so a documented nullable/falsy
    scalar setting can never be accidentally converted into a deletion."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("middleware:\n  audit: true\n  memory: true\n")

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(
        doc,
        {"middleware": {"audit": False, "retries": 0, "label": ""}},
    )

    assert doc["middleware"]["audit"] is False  # falsy value written, not deleted
    assert doc["middleware"]["retries"] == 0
    assert doc["middleware"]["label"] == ""
    assert doc["middleware"]["memory"] is True  # sibling untouched


@pytest.mark.parametrize("word", ["off", "on", "yes", "no", "Off", "NO", "22:00", "2026-12-24", "~", "null", "1_000"])
def test_a_string_setting_reads_back_as_the_same_string(tmp_path: Path, word: str) -> None:
    """The writer is YAML 1.2 and the reader 1.1, so a bare ``off`` came back as False and
    a plugin's "off" switch did nothing. Goes through the real save and the real reader."""
    from graph import config_io
    from graph.config_load import _read_mapping

    path = tmp_path / "langgraph-config.yaml"
    path.write_text("terminal:\n  agent_access: run  # keep me\n", encoding="utf-8")
    doc = config_io.load_yaml_doc(path)
    update = {"terminal": {"agent_access": word, "nested": {"list": [word, "plain"]}}, "top": word}
    config_io.apply_updates_to_yaml(doc, update)
    config_io.save_yaml_doc(doc, path)

    assert _read_mapping(path)[0] == update
    # A second save (another setting changes) must not lose the quotes.
    doc = config_io.load_yaml_doc(path)
    config_io.apply_updates_to_yaml(doc, {"other": {"x": 1}})
    config_io.save_yaml_doc(doc, path)
    assert _read_mapping(path)[0] == {**update, "other": {"x": 1}}


def test_a_hand_written_boolean_word_stays_a_boolean(tmp_path: Path) -> None:
    """Saving another setting must not quote ``enabled: off`` into a truthy string."""
    from graph import config_io
    from graph.config_load import _read_mapping

    path = tmp_path / "langgraph-config.yaml"
    path.write_text("feature:\n  enabled: off\n  name: plain\n", encoding="utf-8")
    doc = config_io.load_yaml_doc(path)
    config_io.apply_updates_to_yaml(doc, {"feature": {"name": "still plain", "live": True}})
    config_io.save_yaml_doc(doc, path)

    assert _read_mapping(path)[0] == {"feature": {"enabled": False, "name": "still plain", "live": True}}
    assert "name: still plain" in path.read_text(encoding="utf-8")  # no needless quotes


def test_apply_updates_top_level_none_writes_null_not_delete(tmp_path: Path) -> None:
    """r5: deletion is confined to NESTED map entries. A documented nullable TOP-LEVEL
    scalar setting sent as None is written through as `null`, not silently dropped —
    the constraint that keeps the contract from redefining nullable scalars."""
    from graph import config_io

    yaml_path = tmp_path / "c.yaml"
    yaml_path.write_text("agent_runtime: acp:proto\nmodel:\n  name: m\n")

    doc = config_io.load_yaml_doc(yaml_path)
    config_io.apply_updates_to_yaml(doc, {"agent_runtime": None})

    assert "agent_runtime" in doc  # key kept, not deleted
    assert doc["agent_runtime"] is None  # written as an explicit null
    assert doc["model"]["name"] == "m"


# ── config_to_dict ───────────────────────────────────────────────────────────


def test_config_to_dict_mirrors_yaml_shape() -> None:
    """The UI works with the dict shape; the YAML schema uses the
    same paths. Keep them in lockstep so round-tripping through
    apply_updates_to_yaml works without path rewrites."""
    from graph.config import LangGraphConfig
    from graph.config_io import config_to_dict

    cfg = LangGraphConfig()
    d = config_to_dict(cfg)

    # Top-level schema surface — all the sections the YAML exposes.
    # Adding a new section here without updating config_to_dict would
    # strand fork-added fields outside the drawer's round-trip.
    # B1 PR-3: config_to_dict is now FIELDS-complete, so this is the FULL
    # top-level key set (agent_runtime / checkpoint / compaction / execute_code
    # / goal / operator_mcp / prompt_cache / routing / telemetry are now emitted
    # too). discord/google are NOT here — they're plugin sections, present only
    # when their plugin is enabled (surfaced via plugin_config), and a default
    # LangGraphConfig() carries no plugin_config.
    # config_to_dict is FIELDS-driven, so the sections it emits are the schema's top-level
    # keys plus the granted exemptions in SETTINGS_EXEMPT_SECTIONS (#2598). Checked as three
    # separate assertions rather than one set equality: a set diff reads as "make the sets
    # match", which invited exactly the wrong fix — appending the new section to the
    # exemption list, turning a red golden green with the feature unreachable from Settings.
    from graph.settings_schema import SETTINGS_EXEMPT_SECTIONS, sections_without_settings_fields

    field_sections = {f.key.split(".", 1)[0] for f in FIELDS}
    emitted = set(d.keys())

    unreachable = sections_without_settings_fields(emitted)
    assert not unreachable, (
        f"config section(s) {unreachable} have no FIELDS entries, so they render NOWHERE in "
        "Settings — the feature ships and no operator can find or enable it without editing "
        "YAML by hand. Add a Field per knob in graph/settings_schema.py. Only if the shape "
        "genuinely cannot be a Field (a nested dict or a list of dicts) grant an exemption in "
        "SETTINGS_EXEMPT_SECTIONS, with a comment saying why."
    )

    unemitted = sorted(field_sections - emitted)
    assert not unemitted, (
        f"FIELDS declares section(s) {unemitted} that config_to_dict never emits — Settings "
        "would render controls that don't round-trip to YAML."
    )

    stale = sorted(set(SETTINGS_EXEMPT_SECTIONS) - emitted)
    assert not stale, (
        f"SETTINGS_EXEMPT_SECTIONS still exempts {stale}, which the config no longer emits — "
        "drop them, so the exemption list stays a live statement rather than history."
    )
    assert d["model"]["name"] == cfg.model_name
    assert d["model"]["temperature"] == cfg.temperature
    # Secrets are redacted out of the UI-facing dict.
    assert d["model"]["api_key"] == ""
    assert d["auth"]["token"] == ""
    # (Discord and Google are now plugin sections — present only when their
    # plugin is enabled, surfaced via plugin_config, not core blocks.)
    assert d["subagents"]["researcher"]["tools"] == list(cfg.researcher.tools)
    assert d["middleware"]["audit"] == cfg.audit_middleware
    assert d["knowledge"]["top_k"] == cfg.knowledge_top_k
    assert d["skills"]["enabled"] == cfg.skills_enabled
    assert d["skills"]["db_path"] == cfg.skills_db_path
    assert d["identity"]["name"] == cfg.identity_name
    assert d["runtime"]["autostart_on_boot"] == cfg.autostart_on_boot
    assert d["operator"]["allowed_dirs"] == list(cfg.operator_allowed_dirs)


# ── validate_config_dict ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_value,expected_error_fragment",
    [
        ({"model": {"temperature": 3.0}}, "temperature"),
        ({"model": {"temperature": -0.1}}, "temperature"),
        ({"model": {"max_tokens": 0}}, "max_tokens"),
        ({"model": {"max_iterations": 0}}, "max_iterations"),
        ({"subagents": {"researcher": {"max_turns": 0}}}, "max_turns"),
        ({"subagents": {"researcher": {"tools": "not-a-list"}}}, "list"),
        ({"knowledge": {"top_k": 0}}, "top_k"),
        ({"operator": {"allowed_dirs": "not-a-list"}}, "allowed_dirs"),
        ({"operator": {"allowed_dirs": [1, 2]}}, "allowed_dirs"),
    ],
)
def test_validate_rejects_bad_values(bad_value, expected_error_fragment):
    from graph.config_io import validate_config_dict

    ok, err = validate_config_dict(bad_value)
    assert not ok
    assert expected_error_fragment in err


def test_validate_accepts_happy_path():
    from graph.config_io import config_to_dict, validate_config_dict
    from graph.config import LangGraphConfig

    ok, err = validate_config_dict(config_to_dict(LangGraphConfig()))
    assert ok, err


def test_from_yaml_reads_operator_allowed_dirs(tmp_path: Path) -> None:
    """The operator allowlist round-trips through the YAML schema so a
    settings reload (not just first-run setup) can change it."""
    from graph.config import LangGraphConfig

    p = tmp_path / "langgraph-config.yaml"
    p.write_text("operator:\n  allowed_dirs:\n    - /home/kj/projects/foo\n    - /home/kj/projects/bar\n")
    cfg = LangGraphConfig.from_yaml(p)
    assert cfg.operator_allowed_dirs == [
        "/home/kj/projects/foo",
        "/home/kj/projects/bar",
    ]


def test_from_yaml_operator_allowed_dirs_defaults_empty(tmp_path: Path) -> None:
    from graph.config import LangGraphConfig

    p = tmp_path / "langgraph-config.yaml"
    p.write_text("model:\n  name: test\n")
    cfg = LangGraphConfig.from_yaml(p)
    assert cfg.operator_allowed_dirs == []


# ── ensure_live_config (template → live bootstrap) ───────────────────────────


def test_ensure_live_config_seeds_from_example(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    example = tmp_path / "langgraph-config.example.yaml"
    live = tmp_path / "langgraph-config.yaml"
    example.write_text("model:\n  name: from-template\n")
    monkeypatch.setattr(config_io, "config_example_path", lambda: example)
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)

    assert config_io.ensure_live_config() is True
    assert live.exists()
    assert live.read_text() == example.read_text()


def test_ensure_live_config_does_not_clobber_existing(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    example = tmp_path / "langgraph-config.example.yaml"
    live = tmp_path / "langgraph-config.yaml"
    example.write_text("model:\n  name: from-template\n")
    live.write_text("model:\n  name: user-edited\n")
    monkeypatch.setattr(config_io, "config_example_path", lambda: example)
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)

    assert config_io.ensure_live_config() is False
    assert "user-edited" in live.read_text()  # untouched


def test_ensure_live_config_noop_without_example(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    monkeypatch.setattr(config_io, "config_example_path", lambda: tmp_path / "absent.example.yaml")
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: tmp_path / "langgraph-config.yaml")

    assert config_io.ensure_live_config() is False
    assert not (tmp_path / "langgraph-config.yaml").exists()


def test_ensure_live_config_seeds_from_seed_config_env(monkeypatch, tmp_path: Path) -> None:
    # PROTOAGENT_SEED_CONFIG (a baked config-as-code seed) wins over the .example.
    from graph import config_io

    example = tmp_path / "langgraph-config.example.yaml"
    seed = tmp_path / "my-seed.yaml"
    live = tmp_path / "langgraph-config.yaml"
    example.write_text("model:\n  name: from-template\n")
    seed.write_text("model:\n  name: from-seed\n")
    monkeypatch.setattr(config_io, "config_example_path", lambda: example)
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)
    monkeypatch.setenv("PROTOAGENT_SEED_CONFIG", str(seed))

    assert config_io.ensure_live_config() is True
    assert "from-seed" in live.read_text()  # seeded from the env file, not the template


def test_seed_config_env_missing_falls_back_to_example(monkeypatch, tmp_path: Path) -> None:
    # A misconfigured PROTOAGENT_SEED_CONFIG (nonexistent file) degrades to the
    # .example template rather than failing the boot.
    from graph import config_io

    example = tmp_path / "langgraph-config.example.yaml"
    live = tmp_path / "langgraph-config.yaml"
    example.write_text("model:\n  name: from-template\n")
    monkeypatch.setattr(config_io, "config_example_path", lambda: example)
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)
    monkeypatch.setenv("PROTOAGENT_SEED_CONFIG", str(tmp_path / "does-not-exist.yaml"))

    assert config_io.ensure_live_config() is True
    assert "from-template" in live.read_text()


# ── _migrate_dead_max_iterations_default (#2679 QA blocker) ──────────────────
# model.max_iterations was dead (never consumed) before #2679, so every existing
# install's live config was silently sitting at the old placeholder default of
# 50. Once the field started driving the real recursion_limit, an untouched
# live config would drop an existing install's effective cap from ~200 to 50 —
# these guard the one-time, marker-gated fix for that.


def test_migrates_untouched_50_to_2000(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    live = tmp_path / "langgraph-config.yaml"
    live.write_text("model:\n  max_iterations: 50\n  name: protolabs/reasoning\n")
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)

    assert config_io._migrate_dead_max_iterations_default() is True
    assert "max_iterations: 2000" in live.read_text()
    assert (tmp_path / config_io._MAX_ITERATIONS_MIGRATION_MARKER).exists()


def test_leaves_a_custom_value_untouched(monkeypatch, tmp_path: Path) -> None:
    # An operator who already hand-picked a cap (anything other than the dead
    # field's exact old default) must never be silently overridden.
    from graph import config_io

    live = tmp_path / "langgraph-config.yaml"
    live.write_text("model:\n  max_iterations: 100\n")
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)

    assert config_io._migrate_dead_max_iterations_default() is False
    assert "max_iterations: 100" in live.read_text()
    # Still marks it checked so the one-shot never re-runs.
    assert (tmp_path / config_io._MAX_ITERATIONS_MIGRATION_MARKER).exists()


def test_marker_makes_it_truly_one_shot(monkeypatch, tmp_path: Path) -> None:
    # An operator who migrates once, then LATER deliberately sets max_iterations
    # back to 50 on purpose, must keep that choice — the migration never re-fires.
    from graph import config_io

    live = tmp_path / "langgraph-config.yaml"
    live.write_text("model:\n  max_iterations: 50\n")
    (tmp_path / config_io._MAX_ITERATIONS_MIGRATION_MARKER).write_text("")
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)

    assert config_io._migrate_dead_max_iterations_default() is False
    assert "max_iterations: 50" in live.read_text()  # untouched — already migrated once


def test_noop_when_no_live_config(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    monkeypatch.setattr(config_io, "config_yaml_path", lambda: tmp_path / "langgraph-config.yaml")

    assert config_io._migrate_dead_max_iterations_default() is False
    assert not (tmp_path / config_io._MAX_ITERATIONS_MIGRATION_MARKER).exists()


def test_ensure_live_config_runs_the_migration_for_existing_installs(monkeypatch, tmp_path: Path) -> None:
    # The blocker this whole migration exists for: an EXISTING install (live
    # config already present) must get the fix on its next boot, not just fresh
    # installs — ensure_live_config's early-return-if-exists must not skip it.
    from graph import config_io

    live = tmp_path / "langgraph-config.yaml"
    live.write_text("model:\n  max_iterations: 50\n")
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)
    monkeypatch.setattr(config_io, "migrate_legacy_layout", lambda: False)

    assert config_io.ensure_live_config() is False  # live already existed
    assert "max_iterations: 2000" in live.read_text()  # but the migration still ran


# ── apply_seed_merge (merge-on-boot declarative seeding, #2071) ──────────────
#
# The regression these guard is subtle: two-way "deep-merge the seed under live"
# fixes the FIRST image roll and silently stops working on the second, because the
# live file was itself seeded from the old seed and therefore already carries every
# old key. ``test_..._second_roll_updates_untouched_key`` is the one that fails under
# that simpler design, so keep it.


def _seed_env(monkeypatch, tmp_path: Path, seed_text: str, live_text: str | None = None):
    """Wire a baked seed + live config into a tmp instance dir with merging ON."""
    from graph import config_io

    seed = tmp_path / "baked-seed.yaml"
    live = tmp_path / "langgraph-config.yaml"
    seed.write_text(seed_text)
    if live_text is not None:
        live.write_text(live_text)
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: live)
    monkeypatch.setattr(config_io, "config_example_path", lambda: tmp_path / "absent.example.yaml")
    monkeypatch.setenv("PROTOAGENT_SEED_CONFIG", str(seed))
    monkeypatch.setenv("PROTOAGENT_SEED_MERGE", "1")
    return seed, live


def test_apply_seed_merge_noop_when_flag_unset(monkeypatch, tmp_path: Path) -> None:
    """Unset PROTOAGENT_SEED_MERGE ⇒ seed-once behavior, byte-for-byte."""
    from graph import config_io

    _, live = _seed_env(monkeypatch, tmp_path, "a2a:\n  description: from-image\n", "model:\n  name: x\n")
    monkeypatch.delenv("PROTOAGENT_SEED_MERGE", raising=False)

    assert config_io.apply_seed_merge() is None
    assert live.read_text() == "model:\n  name: x\n"
    assert not config_io.seed_snapshot_path().exists()


def test_apply_seed_merge_noop_without_baked_seed(monkeypatch, tmp_path: Path) -> None:
    """The bundled .example is NOT merge-eligible — only PROTOAGENT_SEED_CONFIG."""
    from graph import config_io

    _, live = _seed_env(monkeypatch, tmp_path, "a2a:\n  description: x\n", "model:\n  name: x\n")
    monkeypatch.delenv("PROTOAGENT_SEED_CONFIG", raising=False)

    assert config_io.apply_seed_merge() is None
    assert live.read_text() == "model:\n  name: x\n"


def test_apply_seed_merge_adds_new_declarative_block(monkeypatch, tmp_path: Path) -> None:
    """The reported bug: a volume seeded before ``a2a:`` existed never sees it."""
    from graph import config_io

    _seed_env(
        monkeypatch,
        tmp_path,
        "model:\n  name: gpt\na2a:\n  description: Vera, PR reviewer\n",
        "model:\n  name: gpt\n",  # seeded before the a2a block was baked
    )

    out = config_io.apply_seed_merge()
    # A wholly-absent block lands as one subtree (so the seed's own comments for it
    # ride along) and is reported by its root; per-leaf paths are for keys added
    # into a section the live config already has.
    assert out["added"] == ["a2a"]
    assert config_io.load_yaml_doc(config_io.config_yaml_path())["a2a"]["description"] == ("Vera, PR reviewer")


def test_apply_seed_merge_adds_leaf_into_existing_section(monkeypatch, tmp_path: Path) -> None:
    """A new key inside a section the live config already has is reported per-leaf."""
    from graph import config_io

    _, live = _seed_env(
        monkeypatch,
        tmp_path,
        "a2a:\n  description: d\n  skills:\n    - pr_review\n",
        "a2a:\n  description: d\n",
    )

    out = config_io.apply_seed_merge()
    assert out["added"] == ["a2a.skills"]
    assert config_io.load_yaml_doc(live)["a2a"]["skills"] == ["pr_review"]


def test_apply_seed_merge_second_roll_updates_untouched_key(monkeypatch, tmp_path: Path) -> None:
    """THE case two-way merge cannot do: the image CHANGES a key it already shipped.

    Roll 1 introduces ``a2a.description``; roll 2 rewords it. The operator never
    touched it, so it must track the image both times."""
    from graph import config_io

    seed, live = _seed_env(
        monkeypatch, tmp_path, "model:\n  name: gpt\na2a:\n  description: Vera, PR reviewer\n", "model:\n  name: gpt\n"
    )
    config_io.apply_seed_merge()  # roll 1

    seed.write_text("model:\n  name: gpt\na2a:\n  description: Vera, formal reviewer\n")
    out = config_io.apply_seed_merge()  # roll 2

    assert "a2a.description" in out["updated"]
    assert config_io.load_yaml_doc(live)["a2a"]["description"] == "Vera, formal reviewer"


def test_apply_seed_merge_keeps_operator_edit(monkeypatch, tmp_path: Path) -> None:
    """An operator edit always wins and is never reverted by a later roll."""
    from graph import config_io

    seed, live = _seed_env(
        monkeypatch, tmp_path, "model:\n  name: gpt\n  temperature: 0.2\n", "model:\n  name: gpt\n  temperature: 0.2\n"
    )
    config_io.apply_seed_merge()  # establish the baseline

    live.write_text("model:\n  name: gpt\n  temperature: 0.9\n")  # operator edits in the console
    seed.write_text("model:\n  name: gpt\n  temperature: 0.5\n")  # image bumps its default
    out = config_io.apply_seed_merge()

    assert "model.temperature" in out["kept"]
    assert config_io.load_yaml_doc(live)["model"]["temperature"] == 0.9


def test_apply_seed_merge_without_baseline_never_overwrites(monkeypatch, tmp_path: Path) -> None:
    """Existing volumes have no snapshot: first merge boot may ADD but never overwrite."""
    from graph import config_io

    _, live = _seed_env(
        monkeypatch,
        tmp_path,
        "model:\n  name: from-image\na2a:\n  description: new\n",
        "model:\n  name: operator-chose-this\n",
    )
    assert not config_io.seed_snapshot_path().exists()

    out = config_io.apply_seed_merge()
    doc = config_io.load_yaml_doc(live)
    assert doc["model"]["name"] == "operator-chose-this"  # untouched — no baseline
    assert doc["a2a"]["description"] == "new"  # genuinely new key still lands
    assert "model.name" in out["kept"]
    assert config_io.seed_snapshot_path().exists()  # baseline now exists for roll 2


def test_apply_seed_merge_writes_snapshot_on_noop(monkeypatch, tmp_path: Path) -> None:
    """A fresh volume seeded verbatim still needs a baseline, or roll 2 has none."""
    from graph import config_io

    text = "model:\n  name: gpt\n"
    _seed_env(monkeypatch, tmp_path, text, text)

    out = config_io.apply_seed_merge()
    assert out["added"] == [] and out["updated"] == []
    assert config_io.seed_snapshot_path().exists()


def test_apply_seed_merge_snapshot_is_0600(monkeypatch, tmp_path: Path) -> None:
    """The snapshot copies whatever the image baked — keep it as tight as secrets.yaml."""
    from graph import config_io

    _seed_env(monkeypatch, tmp_path, "model:\n  name: gpt\n", "model:\n  name: gpt\n")
    config_io.apply_seed_merge()

    # Owner-only, portably: 0o600 on POSIX; an owner-only ACL on Windows (st_mode
    # can't express it there — see tests/privacy_asserts, #2412 phase 4).
    assert_owner_only(config_io.seed_snapshot_path())


def test_apply_seed_merge_retracts_untouched_dropped_key(monkeypatch, tmp_path: Path) -> None:
    """The image can retract a setting it once shipped, not just change one."""
    from graph import config_io

    seed, live = _seed_env(
        monkeypatch, tmp_path, "model:\n  name: gpt\n  top_p: 0.9\n", "model:\n  name: gpt\n  top_p: 0.9\n"
    )
    config_io.apply_seed_merge()

    seed.write_text("model:\n  name: gpt\n")  # image drops top_p
    out = config_io.apply_seed_merge()

    assert "model.top_p" in out["removed"]
    assert "top_p" not in config_io.load_yaml_doc(live)["model"]


def test_apply_seed_merge_retraction_spares_operator_edit(monkeypatch, tmp_path: Path) -> None:
    """Retraction is guarded: a key the operator edited survives the image dropping it."""
    from graph import config_io

    seed, live = _seed_env(
        monkeypatch, tmp_path, "model:\n  name: gpt\n  top_p: 0.9\n", "model:\n  name: gpt\n  top_p: 0.9\n"
    )
    config_io.apply_seed_merge()

    live.write_text("model:\n  name: gpt\n  top_p: 0.5\n")  # operator tuned it
    seed.write_text("model:\n  name: gpt\n")  # image drops it
    config_io.apply_seed_merge()

    assert config_io.load_yaml_doc(live)["model"]["top_p"] == 0.5


def test_apply_seed_merge_never_writes_a_secret_into_the_live_yaml(monkeypatch, tmp_path: Path) -> None:
    """Credentials are deploy state — a baked secret must not land in the exportable YAML (#877)."""
    from graph import config_io

    section, key = config_io.secret_paths()[0]
    _, live = _seed_env(
        monkeypatch, tmp_path, f"{section}:\n  {key}: sk-baked-secret\nmodel:\n  name: gpt\n", "model:\n  name: gpt\n"
    )

    config_io.apply_seed_merge()
    assert "sk-baked-secret" not in live.read_text()


def test_apply_seed_merge_preserves_comments_and_unknown_keys(monkeypatch, tmp_path: Path) -> None:
    """The merge rewrites the live YAML — fork sections and comments must survive."""
    from graph import config_io

    _, live = _seed_env(
        monkeypatch,
        tmp_path,
        "model:\n  name: gpt\na2a:\n  description: new\n",
        "# operator's own note\nmodel:\n  name: gpt\nfork_only_section:\n  keep: me\n",
    )

    config_io.apply_seed_merge()
    text = live.read_text()
    assert "fork_only_section" in text and "keep" in text
    if config_io._HAS_RUAMEL:  # comment preservation is ruamel-only, as elsewhere
        assert "operator's own note" in text


def test_apply_seed_merge_survives_a_broken_seed(monkeypatch, tmp_path: Path) -> None:
    """A malformed seed logs and leaves the live config alone — booting stale beats not booting."""
    from graph import config_io

    original = "model:\n  name: gpt\n"
    seed, live = _seed_env(monkeypatch, tmp_path, original, original)
    seed.write_text("model:\n  name: [unclosed\n")

    assert config_io.apply_seed_merge() is None
    assert live.read_text() == original


def test_apply_seed_merge_respects_explicit_none(monkeypatch, tmp_path: Path) -> None:
    """A key explicitly set to null is a real operator value, not an absent key."""
    from graph import config_io

    seed, live = _seed_env(monkeypatch, tmp_path, "model:\n  name: gpt\n", "model:\n  name: gpt\n")
    config_io.apply_seed_merge()

    live.write_text("model:\n  name: null\n")  # operator explicitly blanked it
    seed.write_text("model:\n  name: from-image\n")
    config_io.apply_seed_merge()

    assert config_io.load_yaml_doc(live)["model"]["name"] is None


# ── SOUL.md dual-path ────────────────────────────────────────────────────────


def test_read_soul_falls_back_to_source(monkeypatch, tmp_path: Path) -> None:
    """When the instance has no SOUL.md yet, fall through to the bundled seed so
    a fresh agent still shows a persona."""
    from graph import config_io

    fake_source = tmp_path / "SOUL-source.md"
    fake_source.write_text("from source", encoding="utf-8")
    # An empty instance root → no <root>/config/SOUL.md, exercising the seed fallback.
    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path / "empty-home"))
    monkeypatch.setattr(config_io, "soul_source_path", lambda: fake_source)

    assert config_io.read_soul() == "from source"


def test_read_soul_prefers_instance(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "SOUL.md").write_text("instance wins", encoding="utf-8")
    source = tmp_path / "SOUL-source.md"
    source.write_text("source loses", encoding="utf-8")

    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    monkeypatch.setattr(config_io, "soul_source_path", lambda: source)

    assert config_io.read_soul() == "instance wins"


def test_write_soul_writes_instance_soul(monkeypatch, tmp_path: Path) -> None:
    """write_soul persists to the instance's <root>/config/SOUL.md (mkdir parents)."""
    from graph import config_io

    home = tmp_path / "home"
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))

    written = config_io.write_soul("hello world")
    target = home / "config" / "SOUL.md"
    assert target in written
    assert target.read_text() == "hello world"


def test_soul_revision_hashes_the_current_persona(monkeypatch, tmp_path: Path) -> None:
    """soul_revision() is a short SHA-1 of the effective persona — for tagging telemetry."""
    import hashlib

    from graph import config_io

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "SOUL.md").write_text("persona text", encoding="utf-8")
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))

    assert config_io.soul_revision() == hashlib.sha1(b"persona text").hexdigest()[:8]


def test_soul_revision_empty_when_no_persona(monkeypatch, tmp_path: Path) -> None:
    from graph import config_io

    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr(config_io, "soul_source_path", lambda: tmp_path / "no-seed.md")
    assert config_io.soul_revision() == ""


# ── ensure_live_soul (persona seed / placeholder heal) ───────────────────────

# A minimal stand-in for the shipped starter SOUL — its whole job is to be
# replaced, so the marker is the signal that a live SOUL was never authored.
_PLACEHOLDER = "# Soul\n\n**Replace this file.** Starter persona doc.\n"


def test_ensure_live_soul_seeds_when_absent(monkeypatch, tmp_path: Path) -> None:
    """No live SOUL → seed the baked persona so it's present + console-editable."""
    from graph import config_io

    home = tmp_path / "home"
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    source = tmp_path / "SOUL-source.md"
    source.write_text("I am Jon, the GTM strategist.", encoding="utf-8")
    monkeypatch.setattr(config_io, "soul_source_path", lambda: source)

    assert config_io.ensure_live_soul() is True
    assert (home / "config" / "SOUL.md").read_text(encoding="utf-8") == "I am Jon, the GTM strategist."


def test_ensure_live_soul_heals_placeholder(monkeypatch, tmp_path: Path) -> None:
    """A live SOUL still carrying the starter placeholder is un-authored: replace
    it with the baked persona (the bug — a placeholder shadowing a baked soul)."""
    from graph import config_io

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "SOUL.md").write_text(_PLACEHOLDER, encoding="utf-8")
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    source = tmp_path / "SOUL-source.md"
    source.write_text("real persona", encoding="utf-8")
    monkeypatch.setattr(config_io, "soul_source_path", lambda: source)

    assert config_io.ensure_live_soul() is True
    assert (home / "config" / "SOUL.md").read_text(encoding="utf-8") == "real persona"


def test_ensure_live_soul_does_not_clobber_authored(monkeypatch, tmp_path: Path) -> None:
    """A real (non-placeholder) live SOUL is never overwritten — seed-not-force."""
    from graph import config_io

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "SOUL.md").write_text("operator-authored persona", encoding="utf-8")
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    source = tmp_path / "SOUL-source.md"
    source.write_text("baked persona", encoding="utf-8")
    monkeypatch.setattr(config_io, "soul_source_path", lambda: source)

    assert config_io.ensure_live_soul() is False
    assert (home / "config" / "SOUL.md").read_text(encoding="utf-8") == "operator-authored persona"


def test_ensure_live_soul_seeds_from_seed_soul_env(monkeypatch, tmp_path: Path) -> None:
    """PROTOAGENT_SEED_SOUL (a baked persona-as-code file) wins over the bundle."""
    from graph import config_io

    home = tmp_path / "home"
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    bundle = tmp_path / "SOUL-source.md"
    bundle.write_text("from bundle", encoding="utf-8")
    seed = tmp_path / "my-persona.md"
    seed.write_text("from seed env", encoding="utf-8")
    monkeypatch.setattr(config_io, "soul_source_path", lambda: bundle)
    monkeypatch.setenv("PROTOAGENT_SEED_SOUL", str(seed))

    assert config_io.ensure_live_soul() is True
    assert (home / "config" / "SOUL.md").read_text(encoding="utf-8") == "from seed env"


def test_ensure_live_soul_wont_seed_placeholder_over_placeholder(monkeypatch, tmp_path: Path) -> None:
    """When the bundle itself is still the starter placeholder there's nothing real
    to seed — leave the live placeholder untouched rather than rewrite it."""
    from graph import config_io

    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "SOUL.md").write_text(_PLACEHOLDER, encoding="utf-8")
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))
    source = tmp_path / "SOUL-source.md"
    source.write_text(_PLACEHOLDER, encoding="utf-8")
    monkeypatch.setattr(config_io, "soul_source_path", lambda: source)

    assert config_io.ensure_live_soul() is False
    assert (home / "config" / "SOUL.md").read_text(encoding="utf-8") == _PLACEHOLDER


# ── Gateway model listing ────────────────────────────────────────────────────


def test_list_gateway_models_success(monkeypatch):
    from graph import config_io

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {
        "data": [
            {"id": "model-b"},
            {"id": "model-a"},
            {"id": "model-c"},
        ],
    }

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.return_value = fake_response

    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    # Public IP literal: passes the egress guard (#871) without needing DNS in CI.
    models, err = config_io.list_gateway_models("http://8.8.8.8:4000/v1", "test-key")
    assert err == ""
    assert models == ["model-a", "model-b", "model-c"]  # sorted
    called_url = fake_client.get.call_args[0][0]
    assert called_url == "http://8.8.8.8:4000/v1/models"


def test_list_gateway_models_empty_base_returns_error():
    from graph.config_io import list_gateway_models

    models, err = list_gateway_models("", "key")
    assert models == []
    assert "api_base" in err


def test_list_gateway_models_malformed_url_returns_error_not_raise(monkeypatch):
    """A malformed api_base makes httpx raise InvalidURL — which is NOT an
    httpx.HTTPError subclass, so it would propagate as a 500 and lock the setup
    wizard's runtime step. The probe must catch it and return a clean, fixable error.
    Regression for the new-user setup-wizard hang."""
    import httpx

    from graph import config_io

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.side_effect = httpx.InvalidURL("Invalid port: '4000\\'")
    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    # 8.8.8.8 passes the egress guard, so we reach the (mocked) get → InvalidURL path.
    models, err = config_io.list_gateway_models("http://8.8.8.8:4000/v1", "key")
    assert models == []
    assert "invalid api_base" in err and "InvalidURL" in err


def test_list_gateway_models_http_error(monkeypatch):
    from graph import config_io

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.side_effect = httpx.ConnectError("no route to host")

    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    models, err = config_io.list_gateway_models("http://8.8.8.8/v1")
    assert models == []
    assert "Nothing is answering at http://8.8.8.8/v1/models" in err


def test_list_gateway_models_bad_status(monkeypatch):
    from graph import config_io

    fake_response = MagicMock()
    fake_response.status_code = 401
    fake_response.text = "unauthorized-secret-leak"

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.return_value = fake_response

    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    models, err = config_io.list_gateway_models("http://8.8.8.8/v1", "bad-key")
    assert models == []
    assert "401" in err
    assert "unauthorized-secret-leak" not in err  # raw upstream body not echoed (#871)


def test_list_gateway_models_blocks_internal_api_base(monkeypatch):
    """#871 SSRF: an api_base pointed at cloud-metadata / an internal host is blocked
    BEFORE any request (no probe, no echoed body)."""
    from graph import config_io

    called = {"n": 0}
    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.side_effect = lambda *a, **k: called.__setitem__("n", called["n"] + 1)
    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    models, err = config_io.list_gateway_models("http://169.254.169.254/latest/v1")
    assert models == [] and "blocked" in err
    assert called["n"] == 0  # never hit the network


def test_list_gateway_models_allows_localhost_api_base(monkeypatch):
    """A custom api_base is an operator-configured gateway — most commonly localhost
    (Ollama / LM Studio / local vLLM / LiteLLM). allow_private (mirroring the fleet-remote
    probe) lets it through the SSRF guard while link-local/metadata stays blocked. Regression
    for "connection failed — api_base host is blocked by the egress guard" on a local gateway."""
    from graph import config_io

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {"data": [{"id": "llama3"}]}

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.return_value = fake_response
    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    models, err = config_io.list_gateway_models("http://127.0.0.1:11434/v1")
    assert err == ""  # not blocked — the probe reached the (mocked) gateway
    assert models == ["llama3"]
    assert fake_client.get.call_args[0][0] == "http://127.0.0.1:11434/v1/models"


def test_validate_model_connection_allows_localhost_api_base(monkeypatch):
    """Same fix on the completion probe: a localhost gateway is not blocked by egress."""
    from graph import config_io

    fake_response = MagicMock()
    fake_response.status_code = 200

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.post.return_value = fake_response
    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    ok, err = config_io.validate_model_connection("http://127.0.0.1:11434/v1", model="llama3")
    assert ok is True and err == ""
    assert fake_client.post.call_args[0][0] == "http://127.0.0.1:11434/v1/chat/completions"


# ── list_available_tools ─────────────────────────────────────────────────────


def test_list_available_tools_returns_starter_set():
    from graph.config_io import list_available_tools

    names = list_available_tools()
    # Lock in the template's starter set — forks replace these but
    # the drawer's CheckboxGroup populates from this call, so the
    # contract is "return tool names in a stable list".
    assert "current_time" in names
    assert "calculator" in names
    assert "web_search" in names
    assert "fetch_url" in names
    # Memory + scheduler tools appear in the wizard checklist even
    # when no store / scheduler has been constructed yet — otherwise
    # the user couldn't enable them on a fresh boot.
    assert "memory_save" in names
    assert "schedule_task" in names
    assert "list_schedules" in names
    assert "cancel_schedule" in names
    assert all(isinstance(n, str) for n in names)
    # No duplicates — list_available_tools dedupes between the
    # backend-bound tools and the static name lists.
    assert len(names) == len(set(names))


# ── Setup wizard marker ─────────────────────────────────────────────────────


def test_setup_marker_lifecycle(monkeypatch, tmp_path):
    """Marker presence = wizard skipped. Mark → present. Reset → gone.
    Reset on a missing marker is a no-op, not an error."""
    from graph import config_io

    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path))

    assert config_io.is_setup_complete() is False

    config_io.mark_setup_complete()
    assert config_io.is_setup_complete() is True
    assert config_io.setup_marker_path().exists()

    config_io.mark_setup_complete()  # idempotent
    assert config_io.is_setup_complete() is True

    config_io.reset_setup()
    assert config_io.is_setup_complete() is False

    config_io.reset_setup()  # no-op on missing marker — doesn't raise


def test_mark_setup_complete_creates_parent_dir(monkeypatch, tmp_path):
    """If the instance config dir doesn't exist yet, mark_setup_complete must
    create it — otherwise a fresh instance with a pristine filesystem fails
    on first wizard run."""
    from graph import config_io

    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path / "fresh"))

    config_io.mark_setup_complete()
    assert config_io.setup_marker_path().exists()


# ── SOUL.md presets ─────────────────────────────────────────────────────────


def test_list_soul_presets_returns_shipped_starters():
    """The template ships the presets the archetype catalog seeds from,
    plus ``blank`` for the write-your-own path. Add a file to
    config/soul-presets/ and it should appear here automatically — no
    registry."""
    from graph.config_io import list_soul_presets

    presets = list_soul_presets()
    assert "base" in presets
    assert "blank" in presets
    assert "cowork" in presets
    assert "project-manager" in presets


def test_list_soul_presets_sorted():
    from graph.config_io import list_soul_presets

    presets = list_soul_presets()
    assert presets == sorted(presets)


def test_read_soul_preset_returns_content():
    from graph.config_io import read_soul_preset

    content = read_soul_preset("base")
    assert "protoagent" in content.lower()
    assert content.strip().startswith("#")  # markdown h1


def test_archetype_catalog_soul_presets_resolve():
    """Every ``soul_preset`` the archetype catalog names must resolve to a
    shipped preset file — retiring a preset without updating the catalog
    would make the wizard's persona step silently seed nothing (empty
    string means 'user didn't pick a preset')."""
    import json

    from graph.config_io import read_soul_preset

    catalog_path = Path(__file__).resolve().parents[1] / "config" / "archetype-catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    for row in catalog["archetypes"]:
        preset = row.get("soul_preset")
        if not preset:
            continue  # inline-`soul` rows don't reference a preset file
        assert read_soul_preset(preset) != "", (
            f"archetype '{row['id']}' points at soul_preset '{preset}' "
            "but it does not resolve under config/soul-presets/"
        )


def test_read_soul_preset_unknown_returns_empty():
    """Unknown preset names must return '' not raise — the wizard
    treats empty as 'user didn't pick a preset, keep textarea as-is'."""
    from graph.config_io import read_soul_preset

    assert read_soul_preset("not-a-real-preset") == ""
    assert read_soul_preset("") == ""


@pytest.mark.parametrize(
    "malicious",
    [
        "../secret",
        "../../etc/passwd",
        "../../../etc/passwd",
        "subdir/../../../outside",
        "/etc/hosts",
        "..",
        "../../graph/config",  # try to read a real repo file via ../../
    ],
)
def test_read_soul_preset_rejects_path_traversal(malicious):
    """CRITICAL: the preset name must not let a caller escape
    ``config/soul-presets/``. Every ``..`` or absolute path
    should return empty string, not read an arbitrary .md file
    elsewhere on disk."""
    from graph.config_io import read_soul_preset

    assert read_soul_preset(malicious) == ""


def test_list_soul_presets_missing_dir_returns_empty(monkeypatch, tmp_path):
    """If a fork accidentally deletes the presets dir, the wizard
    should render an empty dropdown, not crash."""
    from graph import config_io

    fake = tmp_path / "does-not-exist"
    monkeypatch.setattr(config_io, "presets_dir", lambda: fake)

    assert config_io.list_soul_presets() == []


# ── instance installed-plugin config resolution (ADR 0055 P0) ────────────────────


def test_instance_resolves_installed_plugin_config(tmp_path, monkeypatch):
    """A plugin installed under the instance's plugins dir
    (``instance_paths().plugins_dir``, a sibling of ``config/``) has its config
    section resolved by ``_resolve_plugin_config`` — no de-scope dance, since the
    instance root IS the scoped leaf and config + plugins share one tier."""
    from graph.config import _resolve_plugin_config

    home = tmp_path / "home"
    pdir = home / "plugins" / "demo"  # instance plugins live at <root>/plugins
    pdir.mkdir(parents=True)
    (pdir / "protoagent.plugin.yaml").write_text(
        'id: demo\nname: Demo\nversion: 0.1.0\ndescription: t\nconfig_section: demo\nconfig:\n  db_path: ""\n'
    )
    monkeypatch.setenv("PROTOAGENT_HOME", str(home))  # instance_paths().plugins_dir == <home>/plugins
    data = {"plugins": {"enabled": ["demo"]}, "demo": {"db_path": "/sandbox/x.db"}}
    out = _resolve_plugin_config(data, {}, config_dir=home / "config")
    assert out.get("demo", {}).get("db_path") == "/sandbox/x.db"


# ── #2598: a shipped-but-unreachable config section must fail loudly ─────────


def test_a_section_with_no_fields_is_reported_as_unreachable():
    """The 2026-08-11 scenario, replayed: a new config section lands with no FIELDS
    entries. It must be named as unreachable, not quietly tolerated.

    (That case was `onboarding`, which now carries real FIELDS — review caught it before it
    merged. Hence an invented name here: pinning the guard to a section that has since been
    fixed would leave the test passing for the wrong reason.)"""
    from graph.settings_schema import sections_without_settings_fields

    emitted = {"model", "auth", "brand_new_feature"}

    assert sections_without_settings_fields(emitted) == ["brand_new_feature"]


def test_granted_exemptions_are_not_reported():
    from graph.settings_schema import SETTINGS_EXEMPT_SECTIONS, sections_without_settings_fields

    assert sections_without_settings_fields(set(SETTINGS_EXEMPT_SECTIONS)) == []


def test_the_exemption_list_lives_outside_the_test_so_widening_is_deliberate():
    """The point of the fix. The exemption used to be a set literal INSIDE the golden, so
    widening it was an incidental edit in the file you were already making green. It now
    lives next to FIELDS, where adding a member is a reviewable change to a named allowlist
    that asks you to justify it."""
    import inspect

    from graph import settings_schema

    assert isinstance(settings_schema.SETTINGS_EXEMPT_SECTIONS, tuple)
    src = inspect.getsource(settings_schema)
    i = src.index("SETTINGS_EXEMPT_SECTIONS: tuple")
    preamble = src[max(0, i - 1400) : i]
    # The comment has to carry the BAR, or the allowlist is just a set literal in a new home.
    assert "render" in preamble and "NOWHERE" in preamble
    assert "genuinely cannot be a Field" in preamble


def test_the_failure_message_names_the_consequence_not_a_set_diff():
    """A set-equality diff reads as 'make the sets match', which is what invited appending
    to the exemption. The message must say what the failure MEANS."""
    from graph.config import LangGraphConfig
    from graph.config_io import config_to_dict
    from graph.settings_schema import sections_without_settings_fields

    d = config_to_dict(LangGraphConfig())
    unreachable = sections_without_settings_fields(set(d) | {"invented_section"})
    assert unreachable == ["invented_section"]
    # …and the golden's own message (asserted here so it can't be reworded into a diff).
    import pathlib

    body = pathlib.Path(__file__).read_text(encoding="utf-8")
    assert "render NOWHERE in" in body and "Add a Field per knob" in body


@pytest.mark.parametrize("probe", ["list_gateway_models", "validate_model_connection"])
@pytest.mark.parametrize(
    "error, expected",
    [
        (
            httpx.ConnectError("[Errno 61] Connection refused"),
            "Nothing is answering at {url}. Is the server running, and is the port right? (connection refused)",
        ),
        (httpx.ConnectTimeout("secret detail"), "The endpoint didn't answer in time. (timeout)"),
        (httpx.ReadTimeout("secret detail"), "The endpoint didn't answer in time. (timeout)"),
        (httpx.RemoteProtocolError("disconnected"), "connection failed: disconnected"),
    ],
)
def test_model_probe_transport_hints(monkeypatch, probe, error, expected):
    from graph import config_io

    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.side_effect = error
    fake_client.post.side_effect = error
    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    base = "http://127.0.0.1:11434/v1"
    if probe == "list_gateway_models":
        result, err = config_io.list_gateway_models(base)
        assert result == []
        url = base + "/models"
    else:
        result, err = config_io.validate_model_connection(base, model="llama3")
        assert result is False
        url = base + "/chat/completions"
    assert err == expected.format(url=url)


@pytest.mark.parametrize("probe", ["list_gateway_models", "validate_model_connection"])
@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_model_probe_status_hints_never_echo_body(monkeypatch, probe, status):
    from graph import config_io

    fake_response = MagicMock()
    fake_response.status_code = status
    fake_response.text = "upstream-secret"
    fake_response.json.return_value = {"error": {"message": "upstream-secret"}}
    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.get.return_value = fake_response
    fake_client.post.return_value = fake_response
    monkeypatch.setattr("httpx.Client", lambda **kw: fake_client)

    base = "http://127.0.0.1:11434/v1"
    if probe == "list_gateway_models":
        result, err = config_io.list_gateway_models(base)
        assert result == []
        fallback = "HTTP 500 from the gateway's /models"
    else:
        result, err = config_io.validate_model_connection(base, model="llama3")
        assert result is False
        fallback = "HTTP 500"
    if status in (401, 403):
        assert err == f"The endpoint rejected the key. Check the API key. (HTTP {status})"
    elif status == 404:
        assert err == "No such endpoint or model. Check the URL (it usually ends in /v1) and the model name. (HTTP 404)"
    else:
        assert err == fallback
    assert "upstream-secret" not in err
    fake_response.json.assert_not_called()


@pytest.mark.parametrize(
    ("base", "seconds"),
    [
        ("http://127.0.0.1:11434/v1", 120.0),
        ("http://localhost:1234/v1", 120.0),
        ("http://[::1]:11434/v1", 120.0),
        ("https://api.openai.com/v1", 20.0),
        ("https://127.0.0.1.example.com/v1", 20.0),
    ],
)
def test_a_local_model_gets_time_to_load_before_the_connection_test_gives_up(monkeypatch, base, seconds):
    """A 9 GB model takes longer than a hosted API's limit to load from cold."""
    from graph import config_io

    seen = {}
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_client = MagicMock()
    fake_client.__enter__ = lambda self: fake_client
    fake_client.__exit__ = lambda *args: None
    fake_client.post.return_value = fake_response

    def _client(**kw):
        seen.update(kw)
        return fake_client

    monkeypatch.setattr("httpx.Client", _client)
    config_io.validate_model_connection(base, api_key="k", model="m")
    assert seen["timeout"] == seconds
