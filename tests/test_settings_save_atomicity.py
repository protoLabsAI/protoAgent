"""A settings save whose reload fails must leave the config exactly as it was.

The bug this pins (found live): `_apply_settings_changes` committed the YAML and *then*
rebuilt the graph. A failed rebuild left the new config on disk while the process kept
serving the old graph — so `GET /api/config` and `langgraph-config.yaml` disagreed, and the
NEXT restart booted the very config the rebuild had just rejected.

Reproduced end-to-end before the fix: an ACP-only instance (no gateway key — `create_llm`'s
ACP fallback covers `acp:*`, but `native` needs a real key) was switched to `native`; the
rebuild failed with "Missing credentials", `agent_runtime: native` was written anyway, and
the instance then would not boot at all (`create_llm` raises during `create_agent_graph`,
process exits 1). Recovery required hand-editing YAML — the console can't help, because the
console needs the server that won't start.

`_reload_langgraph_agent` returning False always means nothing was committed (both of its
failure exits return before `STATE.graph = new_graph`), so rolling the YAML back is the
correct response, not a guess.
"""

from pathlib import Path

from tests.privacy_asserts import assert_owner_only

import pytest
import yaml as _yaml

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture
def isolated_config(monkeypatch, tmp_path: Path):
    """Point every config layer at tmp files so a save can't touch the real instance."""
    import graph.config_io as cio

    leaf = tmp_path / "langgraph-config.yaml"
    secrets = tmp_path / "secrets.yaml"
    host = tmp_path / "host-config.yaml"

    monkeypatch.setattr(cio, "config_yaml_path", lambda: leaf)
    monkeypatch.setattr(cio, "secrets_yaml_path", lambda: secrets)

    import infra.paths as paths

    monkeypatch.setattr(paths, "host_config_path", lambda: host, raising=False)
    return leaf, secrets, host


def _read(p: Path):
    return _yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else None


def test_failed_reload_rolls_the_config_back(monkeypatch, isolated_config) -> None:
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("agent_runtime: acp:proto\nmodel:\n  name: m\n")
    before = leaf.read_bytes()

    # The exact live failure: the rebuild can't construct a gateway model without a key.
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed: Missing credentials"))

    ok, messages = ai._apply_settings_changes(config={"agent_runtime": "native"})

    assert ok is False
    assert leaf.read_bytes() == before, "the rejected config must not survive on disk"
    assert _read(leaf)["agent_runtime"] == "acp:proto"
    assert any("rolled back" in m for m in messages), messages


def test_a_rolled_back_save_does_not_also_claim_it_saved(monkeypatch, isolated_config) -> None:
    """The operator reads these messages. "config saved · rebuild failed · rolled back" says
    the config both did and didn't save; the write announcement is retroactively false once
    the undo lands, so it goes — the failure REASON stays."""
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("agent_runtime: acp:proto\n")
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed: Missing credentials"))

    _ok, messages = ai._apply_settings_changes(config={"agent_runtime": "native"})

    assert "config saved" not in messages, messages
    assert any("Missing credentials" in m for m in messages), "keep the reason it failed"
    assert messages[-1].startswith("rolled back"), messages


def test_successful_reload_keeps_the_write(monkeypatch, isolated_config) -> None:
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("agent_runtime: acp:proto\n")
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (True, "reloaded"))

    ok, messages = ai._apply_settings_changes(config={"agent_runtime": "native"})

    assert ok is True
    assert _read(leaf)["agent_runtime"] == "native"
    assert not any("rolled back" in m for m in messages), messages


def test_rollback_deletes_a_secrets_file_the_write_created(monkeypatch, isolated_config) -> None:
    """A first-ever secret must not be left behind by a save that was rejected."""
    leaf, secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("model:\n  name: m\n")
    assert not secrets.exists()
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed: boom"))

    ok, _ = ai._apply_settings_changes(config={"model": {"api_key": "sk-new"}})

    assert ok is False
    assert not secrets.exists(), "a secrets file created by a rejected save must be removed"


def test_rollback_preserves_secrets_file_mode(monkeypatch, isolated_config) -> None:
    """Restoring secrets.yaml must not widen its 0600 permissions."""
    leaf, secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("model:\n  name: m\n")
    secrets.write_text("model:\n  api_key: sk-old\n")
    secrets.chmod(0o600)
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed: boom"))

    ai._apply_settings_changes(config={"model": {"api_key": "sk-new"}})

    assert _read(secrets) == {"model": {"api_key": "sk-old"}}
    assert_owner_only(secrets)


def test_failed_reset_rolls_back_too(monkeypatch, isolated_config) -> None:
    """Reset-to-inherited shares the write-then-reload shape, so it shares the fix:
    dropping an override rebuilds against the INHERITED value, which can fail just as
    easily as setting one."""
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("agent_runtime: acp:proto\nmodel:\n  name: m\n")
    before = leaf.read_bytes()
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed: boom"))

    ok, messages = ai._reset_settings_keys(["agent_runtime"])

    assert ok is False
    assert leaf.read_bytes() == before, "the popped key must come back"
    assert any("rolled back" in m for m in messages), messages


def test_soul_is_not_rolled_back(monkeypatch, isolated_config, tmp_path: Path) -> None:
    """SOUL is authored prose, deliberately outside the rollback: reverting an operator's
    persona edit because an unrelated rebuild failed would destroy work to fix a mismatch
    the persona didn't cause."""
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("model:\n  name: m\n")
    written: list[str] = []
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed: boom"))
    monkeypatch.setattr("graph.config_io.write_soul", lambda s: (written.append(s), [tmp_path / "SOUL.md"])[1])

    ok, _ = ai._apply_settings_changes(soul="# New persona")

    assert ok is False
    assert written == ["# New persona"], "the SOUL write stands even when the reload fails"


def test_apply_settings_deletes_a_nested_map_member_via_none(monkeypatch, isolated_config) -> None:
    """#3275 end-to-end: submitting a surviving map with one member set to None removes
    ONLY that member through the real _apply_settings_changes seam (validate -> persist ->
    reload), and a normal YAML readback confirms it — the caller never hand-edits YAML.
    Sibling projects, an unknown sibling key, and an unrelated section all survive."""
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text(
        "project_board:\n"
        "  projects:\n"
        "    keep:\n"
        "      repo: org/keep\n"
        "    gone:\n"
        "      repo: org/gone\n"
        "  poll_seconds: 30\n"
        "model:\n"
        "  name: m\n"
    )
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (True, "reloaded"))

    ok, _ = ai._apply_settings_changes(config={"project_board": {"projects": {"gone": None}}})

    assert ok is True
    saved = _read(leaf)
    assert "gone" not in saved["project_board"]["projects"]  # removed
    assert saved["project_board"]["projects"]["keep"] == {"repo": "org/keep"}  # sibling kept
    assert saved["project_board"]["poll_seconds"] == 30  # unknown sibling kept
    assert saved["model"]["name"] == "m"  # unrelated section untouched


def test_pure_reload_failure_touches_nothing(monkeypatch, isolated_config) -> None:
    """A bare reload has no write to undo — it must not invent one."""
    leaf, _secrets, _host = isolated_config
    import server.agent_init as ai

    leaf.write_text("model:\n  name: m\n")
    before = leaf.read_bytes()
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (False, "config load failed: boom"))

    ok, messages = ai._apply_settings_changes()

    assert ok is False
    assert leaf.read_bytes() == before
    assert not any("rolled back" in m for m in messages), messages


def test_host_prune_failure_restores_both_config_layers(monkeypatch, isolated_config):
    import server.settings_apply as sa

    leaf, _, host = isolated_config
    leaf.write_text("model:\n  name: leaf-old\n")
    host.write_text("model:\n  name: host-old\n")
    before = {p: p.read_bytes() for p in (leaf, host)}

    def broken_prune(config):
        assert host.read_bytes() != before[host]
        leaf.write_text("model: {}\n")
        raise OSError("prune failed")

    monkeypatch.setattr(sa, "_prune_shadowing_agent_keys", broken_prune)
    ok, messages = sa._apply_settings_changes(config={"model": {"name": "new"}}, layer="host")
    assert not ok and any("prune failed" in m for m in messages)
    assert {p: p.read_bytes() for p in (leaf, host)} == before


def test_leaf_write_failure_restores_preceding_secret_write(monkeypatch, isolated_config):
    import graph.config_io as cio
    import server.settings_apply as sa

    leaf, secrets, _ = isolated_config
    leaf.write_text("model:\n  name: old\n")
    before = leaf.read_bytes()

    def fail_save(*args, **kwargs):
        assert secrets.exists()
        raise OSError("leaf write failed")

    monkeypatch.setattr(cio, "save_yaml_doc", fail_save)
    ok, messages = sa._apply_settings_changes(config={"model": {"api_key": "sk-new"}})
    assert not ok and any("leaf write failed" in m for m in messages)
    assert leaf.read_bytes() == before and not secrets.exists()


def test_host_model_save_clears_the_agents_whole_model_identity(monkeypatch, isolated_config):
    """A Host-console save of ``model.name`` must also clear the agent's ``model.provider``.

    Found live: the agent leaf pinned ``provider: anthropic-oauth`` + a Claude name; the
    host save set ``name: protolabs/reasoning``. Pruning only the agent's ``name`` left
    ``anthropic-oauth`` + ``protolabs/reasoning`` — unbuildable — so every such save rolled
    back. The name/provider pair is one decision; the agent inherits the host's pair whole.
    """
    import server.settings_apply as sa

    leaf, _, host = isolated_config
    leaf.write_text("model:\n  provider: anthropic-oauth\n  name: claude-sonnet-4-5\n  temperature: 1.0\n")
    host.write_text("model:\n  provider: openai\n")

    cleared = sa._prune_shadowing_agent_keys({"model": {"name": "protolabs/reasoning"}})

    assert sorted(cleared) == ["model.name", "model.provider"]
    assert _read(leaf) == {"model": {"temperature": 1.0}}


def test_host_save_of_unrelated_keys_leaves_the_agent_model_identity(monkeypatch, isolated_config):
    import server.settings_apply as sa

    leaf, _, _ = isolated_config
    leaf.write_text("model:\n  provider: anthropic-oauth\n  name: claude-sonnet-4-5\nrouting:\n  fallback_models: [a]\n")

    cleared = sa._prune_shadowing_agent_keys({"routing": {"fallback_models": ["b"]}})

    assert cleared == ["routing.fallback_models"]
    assert _read(leaf) == {"model": {"provider": "anthropic-oauth", "name": "claude-sonnet-4-5"}}


def test_host_save_of_a_gateway_alias_drops_the_native_provider_on_both_layers(monkeypatch, isolated_config):
    """The live failure end to end: host AND agent pinned ``anthropic-oauth``; the Host console
    (which never sends ``model.provider``) saved the bare alias ``protolabs/reasoning``. The
    rebuild got ``anthropic-oauth`` + ``protolabs/reasoning`` and rolled back. Now neither layer
    keeps a provider that cannot run the name just chosen."""
    import server.agent_init as ai

    leaf, _, host = isolated_config
    leaf.write_text(
        "model:\n  name: anthropic-oauth:claude-opus-5-5\n  provider: anthropic-oauth\n  temperature: 1\n"
        "routing:\n  fallback_models: [a]\n"
    )
    host.write_text(
        "model:\n  api_base: https://gw/v1\n  name: anthropic-oauth:claude-opus-5-5\n  provider: anthropic-oauth\n"
    )
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (True, "reloaded"))

    ok, messages = ai._apply_settings_changes(
        config={"model": {"name": ["protolabs/reasoning"]}, "routing": {"fallback_models": []}}, layer="host"
    )

    assert ok, messages
    assert _read(host)["model"] == {"api_base": "https://gw/v1", "name": ["protolabs/reasoning"]}
    assert _read(leaf) == {"model": {"temperature": 1}}
    assert any("cleared model.provider" in m for m in messages), messages


def test_agent_save_of_a_gateway_alias_drops_its_own_native_provider(monkeypatch, isolated_config):
    import server.agent_init as ai

    leaf, _, _ = isolated_config
    leaf.write_text("model:\n  name: anthropic-oauth:claude-opus-5-5\n  provider: anthropic-oauth\n")
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (True, "reloaded"))

    ok, _ = ai._apply_settings_changes(config={"model": {"name": "protolabs/reasoning"}})

    assert ok
    assert _read(leaf) == {"model": {"name": "protolabs/reasoning"}}


def test_a_qualified_model_save_keeps_the_native_provider(monkeypatch, isolated_config):
    """``connection:model`` routes through its connection whatever the provider says — and with
    no explicit registry the native provider is what defines its connection — so leave it."""
    import server.agent_init as ai

    leaf, _, _ = isolated_config
    leaf.write_text("model:\n  name: anthropic-oauth:claude-opus-5-5\n  provider: anthropic-oauth\n")
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (True, "reloaded"))

    ok, _ = ai._apply_settings_changes(config={"model": {"name": ["protolabs:protolabs/reasoning"]}})

    assert ok
    assert _read(leaf)["model"]["provider"] == "anthropic-oauth"
