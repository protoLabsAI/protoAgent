"""Shell approval survives edits outside Settings (#6071)."""

import pytest
import yaml

from graph.config import LangGraphConfig
from graph.config_io import config_yaml_path
from runtime.state import STATE
from server import agent_init

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture
def leaf(monkeypatch):
    path = config_yaml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(STATE, "graph_config", None)

    # Exercise the real config loader and Settings state without compiling a graph.
    def reload():
        STATE.graph_config = _load(path)
        return True, "reloaded"

    monkeypatch.setattr(agent_init, "_reload_langgraph_agent", reload)
    return path


def _load(path):
    """Load the way the server's startup and reload do."""
    return LangGraphConfig.from_yaml(path, seed_approval_baseline=True)


def _edit(path, **settings):
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc.setdefault("filesystem", {}).update(settings)
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")


def test_first_load_seeds_baseline_and_restart_refuses_weaker_values(leaf, caplog):
    _edit(leaf, run_requires_approval=True, bypass_allowed=False, run_auto_approve=["git status"])
    first = _load(leaf)
    assert first.filesystem_bypass_allowed is False
    assert first.filesystem_run_auto_approve == ["git status"]

    _edit(leaf, run_requires_approval=False, bypass_allowed=True, run_auto_approve=["git status", "git diff"])
    loaded = _load(leaf)
    assert loaded.filesystem_run_requires_approval is True
    assert loaded.filesystem_bypass_allowed is False
    assert loaded.filesystem_run_auto_approve == ["git status"]
    for key, disk, kept in (
        ("run_requires_approval", "False", "True"),
        ("bypass_allowed", "True", "False"),
        ("run_auto_approve", "['git status', 'git diff']", "['git status']"),
    ):
        assert any(
            f"filesystem.{key}" in message and disk in message and kept in message
            for message in caplog.messages
        )


def test_unrelated_save_keeps_approval_and_notifies_settings(leaf, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from operator_api.config_routes import register_config_routes

    assert agent_init._apply_settings_changes(config={"filesystem": {"run_requires_approval": True}})[0]
    _edit(leaf, run_requires_approval=False)
    ok, messages = agent_init._apply_settings_changes(config={"model": {"temperature": 0.6}})
    assert ok, messages
    assert STATE.graph_config.filesystem_run_requires_approval is True
    assert any("outside the console" in m and "approval" in m for m in messages)
    monkeypatch.setattr("graph.providers.discovery.cached_gateway_models", lambda *_: SimpleNamespace(models=[]))
    monkeypatch.setattr("graph.providers.discovery.qualified_model_options", lambda *_: [])
    app = FastAPI()
    register_config_routes(app)
    groups = TestClient(app).get("/api/settings/schema").json()["groups"]
    fields = {f["key"]: (f["value"], f["source"]) for g in groups for f in g["fields"]}
    assert fields["filesystem.run_requires_approval"] == (True, "approval_baseline")
    assert fields["model.temperature"] == (0.6, "agent")
    assert _load(leaf).filesystem_run_requires_approval is True


def test_console_can_weaken_only_submitted_fields(leaf):
    _edit(leaf, run_requires_approval=True, bypass_allowed=False)
    _load(leaf)
    _edit(leaf, bypass_allowed=True, run_auto_approve=["git diff"])
    ok, messages = agent_init._apply_settings_changes(config={"filesystem": {"run_requires_approval": False}})
    assert ok, messages
    assert any("outside the console" in m for m in messages)
    assert STATE.graph_config.filesystem_run_requires_approval is False
    restarted = _load(leaf)
    assert restarted.filesystem_run_requires_approval is False
    assert restarted.filesystem_bypass_allowed is False
    assert restarted.filesystem_run_auto_approve == []


def test_only_settings_can_stop_the_delete_prompt(leaf):
    import json

    from graph.approval_baseline import baseline_path

    _load(leaf)
    saved = json.loads(baseline_path(leaf).read_text(encoding="utf-8"))
    del saved["delete_requires_approval"]  # a baseline written before the setting existed
    baseline_path(leaf).write_text(json.dumps(saved), encoding="utf-8")
    _edit(leaf, delete_requires_approval=False)
    assert _load(leaf).filesystem_delete_requires_approval is True

    assert agent_init._apply_settings_changes(config={"filesystem": {"delete_requires_approval": False}})[0]
    assert _load(leaf).filesystem_delete_requires_approval is False
    _edit(leaf, delete_requires_approval=None)  # blank in the file: ask again
    assert _load(leaf).filesystem_delete_requires_approval is True


def test_stricter_edits_apply_but_only_a_save_changes_the_baseline(leaf):
    original = dict(run_requires_approval=False, bypass_allowed=True, run_auto_approve=["git diff", "git status"])
    _edit(leaf, **original)
    assert _load(leaf).filesystem_run_requires_approval is False

    stricter = dict(run_requires_approval=True, bypass_allowed=False, run_auto_approve=["git status"])
    _edit(leaf, **stricter)
    loaded = _load(leaf)
    assert loaded.filesystem_run_requires_approval is True
    assert loaded.filesystem_bypass_allowed is False
    assert loaded.filesystem_run_auto_approve == ["git status"]

    _edit(leaf, **original)
    assert _load(leaf).filesystem_run_requires_approval is False
    _edit(leaf, **stricter)
    ok, messages = agent_init._apply_settings_changes(config={"model": {"temperature": 0.7}})
    assert ok and not any("outside the console" in m for m in messages)
    _edit(leaf, **original)
    restarted = _load(leaf)
    assert restarted.filesystem_run_requires_approval is True
    assert restarted.filesystem_bypass_allowed is False
    assert restarted.filesystem_run_auto_approve == ["git status"]


@pytest.mark.parametrize("config", [None, {"model": {"temperature": 0.6}}])
def test_baseline_write_failure_reports_persisted_soul(leaf, monkeypatch, config):
    from graph.config_io import read_soul

    def unwritable(*_args, **_kwargs):
        raise PermissionError("read-only baseline")

    before = leaf.read_bytes()
    monkeypatch.setattr("graph.approval_baseline.atomic_write", unwritable)
    ok, messages = agent_init._apply_settings_changes(config=config, soul="# Updated persona")
    assert not ok
    assert read_soul() == "# Updated persona"
    assert leaf.read_bytes() == before
    assert any(m.startswith("SOUL saved") for m in messages)
    assert any("approval baseline: read-only baseline" in m for m in messages)
    assert "config saved" not in messages


def test_rejected_save_does_not_authorize_a_later_edit(leaf, monkeypatch):
    _load(leaf)
    monkeypatch.setattr(agent_init, "_reload_langgraph_agent", lambda: (False, "graph rebuild failed"))
    ok, _ = agent_init._apply_settings_changes(config={"filesystem": {"run_requires_approval": False}})
    assert not ok
    _edit(leaf, run_requires_approval=False)
    assert _load(leaf).filesystem_run_requires_approval is True


def test_corrupt_baseline_rejects_before_hydration(leaf, monkeypatch):
    from graph.approval_baseline import baseline_path
    from graph.config_load import ConfigLoadError

    baseline_path(leaf).write_text("{}", encoding="utf-8")
    leaf.write_text("filesystem: {run_requires_approval: false}\nsecrets_manager: {enabled: true}\n", encoding="utf-8")
    monkeypatch.setattr("graph.config._hydrate_external_secrets", lambda *_: pytest.fail("hydrated rejected config"))
    with pytest.raises(ConfigLoadError, match="approval baseline"):
        _load(leaf)


def test_only_console_reset_can_restore_permissive_bypass_default(leaf):
    assert agent_init._apply_settings_changes(config={"filesystem": {"bypass_allowed": False}})[0]
    leaf.write_text("{}\n", encoding="utf-8")
    assert _load(leaf).filesystem_bypass_allowed is False
    ok, messages = agent_init._reset_settings_keys(["filesystem.bypass_allowed"])
    assert ok, messages
    assert STATE.graph_config.filesystem_bypass_allowed is True
    assert _load(leaf).filesystem_bypass_allowed is True


def test_host_save_cannot_authorize_agent_only_settings(leaf):
    _edit(leaf, bypass_allowed=False)
    _load(leaf)
    _edit(leaf, bypass_allowed=True)
    ok, messages = agent_init._apply_settings_changes(config={"filesystem": {"bypass_allowed": True}}, layer="host")
    assert ok, messages
    assert any("outside the console" in m for m in messages)
    assert STATE.graph_config.filesystem_bypass_allowed is False


def test_first_load_of_missing_instance_config_protects_app_defaults(leaf):
    leaf.unlink()
    assert _load(leaf).filesystem_run_requires_approval is True
    leaf.write_text("filesystem: {run_requires_approval: false}\n", encoding="utf-8")
    assert _load(leaf).filesystem_run_requires_approval is True


def test_config_explain_remains_read_only_and_reports_effective_approval(leaf):
    from graph.approval_baseline import baseline_path
    from graph.config_explain import build_config_explain

    build_config_explain()
    assert not baseline_path(leaf).exists()
    _edit(leaf, bypass_allowed=False, run_auto_approve=["git status"])
    _load(leaf)
    leaf.write_text("filesystem: {run_requires_approval: false, run_auto_approve: [whoami]}\n", encoding="utf-8")
    live = _load(leaf)
    for config in (None, live):
        cascade = {f["key"]: (f["value"], f["source"]) for f in build_config_explain(config)["cascade"]}
        assert cascade["filesystem.run_requires_approval"] == (True, "approval_baseline")
        assert cascade["filesystem.bypass_allowed"] == (False, "approval_baseline")
        assert cascade["filesystem.run_auto_approve"] == (["git status"], "approval_baseline")

    # Repairing the file changes the next load, not the running graph's provenance.
    _edit(leaf, run_requires_approval=True, bypass_allowed=False, run_auto_approve=[])
    for config, source in ((live, "approval_baseline"), (None, "agent")):
        cascade = {f["key"]: f["source"] for f in build_config_explain(config)["cascade"]}
        assert cascade["filesystem.run_auto_approve"] == source


def test_plain_load_is_read_only_and_server_seed_failure_is_not_fatal(leaf, monkeypatch, caplog):
    from graph import approval_baseline

    _edit(leaf, run_requires_approval=True)
    assert LangGraphConfig.from_yaml(leaf).filesystem_run_requires_approval is True
    assert not approval_baseline.baseline_path(leaf).exists()

    def unwritable(*_args, **_kwargs):
        raise PermissionError("read-only config dir")

    monkeypatch.setattr(approval_baseline, "atomic_write", unwritable)
    assert _load(leaf).filesystem_run_requires_approval is True
    assert not approval_baseline.baseline_path(leaf).exists()
    assert any("Could not create approval baseline" in m for m in caplog.messages)
