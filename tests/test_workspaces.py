"""Workspaces (ADR 0041) — create / list / run / remove."""

from __future__ import annotations

import os

import pytest
import yaml

from graph.workspaces import manager
from tests.privacy_asserts import assert_owner_only

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    # Make port selection machine-independent: treat every port as OS-free, so _pick_port
    # exercises only the registry logic (the OS probe is covered by its own test below —
    # otherwise these assertions depend on whatever's listening on the test host).
    monkeypatch.setattr(manager, "_port_is_free", lambda port: True)
    return tmp_path / "ws"


def test_new_ls_run_rm(root):
    s = manager.create("alpha")
    # The id is opaque + immutable (`alpha-<4hex>`) and keys the dir; the name is display.
    assert s["name"] == "alpha" and s["id"].startswith("alpha-") and s["id"] != "alpha"
    assert s["port"] == 7872  # :7871 is the dev sandbox's, never a member's
    ws = root / s["id"]
    assert (ws / "config" / "langgraph-config.yaml").exists() and (ws / "workspace.yaml").exists()
    cfg = yaml.safe_load((ws / "config" / "langgraph-config.yaml").read_text())
    assert cfg["instance"]["id"] == s["id"] and cfg["identity"]["name"] == "alpha"

    assert [w["name"] for w in manager.list_workspaces()] == ["alpha"]

    env, argv = manager.run_exec("alpha", [])  # resolves by display name too
    assert env["PROTOAGENT_HOME"] == str(ws)  # <ws> IS the member's instance root
    assert env["PROTOAGENT_INSTANCE"] == s["id"]
    assert "--port" in argv and "7872" in argv

    assert manager.create("beta")["port"] == 7873  # next free port
    with pytest.raises(manager.WorkspaceError):
        manager.create("alpha")  # display-name collision

    # rm keeps the data by default (see TestRemoveKeepsDataUnlessPurged); purge is the
    # irreversible one, and only it deletes the dir.
    assert "workspace" in manager.remove("alpha", purge=True)["removed"] and not ws.exists()


def test_pick_port_skips_os_occupied(root, monkeypatch):
    """_pick_port skips a port held by an UNRELATED process (not just fleet-known ones), so
    a spawned agent doesn't die with EADDRINUSE (the pokemonAgent-on-:7871 collision)."""
    # 7871 is "occupied" by something outside the fleet registry → must be skipped.
    monkeypatch.setattr(manager, "_port_is_free", lambda port: port != 7871)
    assert manager.create("alpha")["port"] == 7872


def test_pick_port_never_assigns_the_dev_instance_port(root):
    """`scripts/dev.sh` binds :7871 whenever it runs, so a member recorded there dies with
    EADDRINUSE the day a dev instance is up. The first member goes to :7872."""
    assert manager._pick_port(None) == manager.DEV_INSTANCE_PORT + 1
    assert manager._pick_port(7871) == 7871  # an explicit port is still honoured


def test_pick_port_skips_ports_other_instances_record_for_stopped_members(root, monkeypatch, tmp_path):
    """Found live: a dev hub handed its new member a port the desktop instance's STOPPED
    designSystem member records. Nothing listens there, so the OS probe reads it free, yet
    that member binds it at its next start. Here the desktop's stopped member records 7871
    and a scoped dev instance's records 7872; both are skipped, so this instance's first
    member gets 7873 and its second 7874."""
    from infra import paths

    desktop = tmp_path / "desktop"
    (desktop / "workspaces" / "designSystem-9062").mkdir(parents=True)
    (desktop / "workspaces" / "designSystem-9062" / "workspace.yaml").write_text(
        "id: designSystem-9062\nname: designSystem\nport: 7871\n"
    )
    dev_member = (
        tmp_path / "box-root" / "dev" / "workspaces" / "claudia-5d75"
    )  # a scoped instance under the plain data home
    dev_member.mkdir(parents=True)
    (dev_member / "workspace.yaml").write_text("id: claudia-5d75\nname: claudia\nport: 7872\n")
    monkeypatch.setattr(paths, "desktop_box_roots", lambda: [desktop])
    assert manager.create("alpha")["port"] == 7873
    assert manager.create("beta")["port"] == 7874  # this instance's own records still count, as before


def test_pick_port_is_unchanged_when_no_other_instance_exists(root):
    """No other instance on the machine: the scan finds nothing and allocation is the old one."""
    assert manager._ports_other_instances_record() == set()
    assert manager.create("alpha")["port"] == 7872


def test_known_box_roots_lists_each_existing_root_once(tmp_path, monkeypatch):
    from infra import paths

    desktop = tmp_path / "desktop"
    desktop.mkdir()
    monkeypatch.setattr(paths, "desktop_box_roots", lambda: [desktop, tmp_path / "missing"])
    (tmp_path / "box-root").mkdir()
    assert paths.known_box_roots() == [
        (tmp_path / "box-root").resolve(),
        desktop.resolve(),
    ]  # box root == data home here: listed once


def test_one_unreadable_record_does_not_void_the_scan(root, monkeypatch, tmp_path):
    """Review: `_read_record` lets an OSError out, so one unreadable workspace.yaml in any
    of the machine's instances aborted the whole scan and `_pick_port` fell back to its own
    instance only. The unreadable record is skipped; every readable one still counts."""
    from infra import paths

    desktop = tmp_path / "desktop"
    for name, port in (("bad-1", 7872), ("good-2", 7873)):
        (desktop / "workspaces" / name).mkdir(parents=True)
        (desktop / "workspaces" / name / "workspace.yaml").write_text(f"id: {name}\nname: {name}\nport: {port}\n")
    monkeypatch.setattr(paths, "desktop_box_roots", lambda: [desktop])
    real = manager._read_record

    def read(ws):
        if ws.name == "bad-1":
            raise PermissionError(13, "Permission denied", str(ws / "workspace.yaml"))
        return real(ws)

    monkeypatch.setattr(manager, "_read_record", read)
    assert manager._ports_other_instances_record() == {7873}
    assert manager.create("alpha")["port"] == 7872  # the unreadable member's port cannot be known
    assert manager.create("beta")["port"] == 7874  # …but the readable one is still skipped


@pytest.mark.skipif(
    os.name == "nt",
    reason="patching os.name to posix makes pathlib refuse every path on Windows; the Linux branch is covered on Linux/macOS",
)
def test_the_linux_desktop_root_is_taurus_config_dir(tmp_path, monkeypatch):
    """Review: the desktop points its sidecar's PROTOAGENT_HOME at Tauri's app_config_dir —
    `$XDG_CONFIG_HOME`/`~/.config/<id>` on Linux, not the data dir. (A fresh copy of the
    module: conftest pins `desktop_box_roots` on the imported one.)"""
    import importlib.util
    import sys

    spec = importlib.util.find_spec("infra.paths")
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert fresh.desktop_box_roots() == [tmp_path / "cfg" / fresh.DESKTOP_APP_ID]
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert fresh.desktop_box_roots() == [tmp_path / "home" / ".config" / fresh.DESKTOP_APP_ID]


def test_the_desktop_root_is_named_after_the_tauri_app_id_on_this_platform():
    """The one `desktop_box_roots` (the deck uses it too since #3497) names the desktop's dir
    after its Tauri identifier on whatever platform runs the suite — the macOS and Windows
    branches get no other coverage. (A fresh copy of the module: conftest pins
    `desktop_box_roots` on the imported one.)"""
    import importlib.util

    spec = importlib.util.find_spec("infra.paths")
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    roots = fresh.desktop_box_roots()
    assert len(roots) == 1 and roots[0].name == fresh.DESKTOP_APP_ID


def test_create_chooses_and_records_its_port_under_the_machine_wide_lock(root, monkeypatch):
    """CodeRabbit (#3492): the cross-instance scan is only a snapshot — two instances creating
    members at the same moment could both read a port as free and both record it. The pick
    and the workspace.yaml reservation happen while the machine-wide lock is held."""
    from filelock import FileLock, Timeout

    from infra import paths

    lock_path = paths.data_home() / manager._PORT_LOCK_NAME
    real_pick = manager._pick_port
    seen: dict = {}

    def pick(explicit):
        probe = FileLock(str(lock_path))
        try:
            probe.acquire(timeout=0)
        except Timeout:
            seen["held"] = True
        else:
            probe.release()
            seen["held"] = False
        return real_pick(explicit)

    monkeypatch.setattr(manager, "_pick_port", pick)
    assert manager.create("alpha")["port"] == 7872
    assert seen == {"held": True}


def test_a_create_that_cannot_get_the_port_lock_fails_cleanly(root, monkeypatch):
    """Another create holding the lock past the timeout: a clear error, no half-made
    workspace left behind, and the next create goes through."""
    from filelock import FileLock

    from infra import paths

    monkeypatch.setattr(manager, "_PORT_LOCK_TIMEOUT_S", 0.2)
    paths.data_home().mkdir(parents=True, exist_ok=True)
    holder = FileLock(str(paths.data_home() / manager._PORT_LOCK_NAME))
    holder.acquire()
    try:
        with pytest.raises(manager.WorkspaceError, match="another agent is being created"):
            manager.create("alpha")
    finally:
        holder.release()
    assert not [p for p in root.iterdir() if p.name.startswith("alpha")] if root.exists() else True
    assert manager.list_workspaces() == []
    assert manager.create("alpha")["port"] == 7872


def test_pick_port_raises_when_range_saturated(root, monkeypatch):
    """A fully-occupied range fails loudly instead of looping forever."""
    monkeypatch.setattr(manager, "_port_is_free", lambda port: False)
    with pytest.raises(manager.WorkspaceError):
        manager.create("alpha")


def test_rename_changes_display_not_id(root):
    s = manager.create("ava")
    out = manager.rename("ava", "nova")
    assert out == {"id": s["id"], "name": "nova"}  # id (slug/data scope) untouched
    ws = manager._find("nova")
    assert ws and ws["id"] == s["id"] and (root / s["id"]).exists()
    cfg = yaml.safe_load((root / s["id"] / "config" / "langgraph-config.yaml").read_text())
    assert cfg["identity"]["name"] == "nova" and cfg["instance"]["id"] == s["id"]
    assert manager._find("nova-x") is None and manager._find(s["id"])["name"] == "nova"

    manager.create("taken")
    with pytest.raises(manager.WorkspaceError):
        manager.rename("nova", "taken")  # display names stay unique
    with pytest.raises(manager.WorkspaceError):
        manager.rename("nova", "host")  # reserved slug


def test_member_self_rename_restamps_its_own_record(root, monkeypatch):
    """A member renaming ITSELF (Settings ▸ Agent ▸ Identity is proxied to the member, so it
    writes the member's identity.name) must restamp its own workspace.yaml — that record is
    what the HUB's fleet list, and so the console's agent switcher/header, displays. Without
    it the tab title and A2A card renamed while the switcher kept the create-time name."""
    s = manager.create("scout")
    ws = root / s["id"]
    # Run as that member: its instance root IS the workspace dir (PROTOAGENT_HOME=<ws>).
    monkeypatch.setattr("infra.paths.instance_paths", lambda: type("P", (), {"instance_root": ws})())

    assert manager.sync_self_display_name("ranger") is None
    rec = yaml.safe_load((ws / "workspace.yaml").read_text())
    assert rec["name"] == "ranger" and rec["label"] == "ranger"
    assert manager._find(s["id"])["label"] == "ranger"  # what the hub lists → the switcher label
    assert manager.sync_self_display_name("ranger") is None  # already in step → no-op

    # A free-form identity.name is kept VERBATIM in `label` (what every surface renders,
    # #2520 — "PA Windows Lifecycle Café" used to silently show as PA_Windows_Lifecycle_Caf);
    # `name` stays the [A-Za-z0-9_-] addressing handle, slugified. No note needed: the
    # display follows exactly, so there is nothing to explain.
    assert manager.sync_self_display_name("PA Windows Lifecycle Café") is None
    rec = yaml.safe_load((ws / "workspace.yaml").read_text())
    assert rec["label"] == "PA Windows Lifecycle Café"
    assert rec["name"] == "PA_Windows_Lifecycle_Caf"
    assert manager._find(s["id"])["label"] == "PA Windows Lifecycle Café"

    # A display with NO addressable characters still saves as the label; the addressing
    # name simply stays put. Only a reserved label is refused (a member masquerading as
    # "host" in the switcher is worse than a stale name) — and never raised: the agent is
    # already running under the new identity, so a stale label must never fail the reload.
    assert manager.sync_self_display_name("!!!") is None
    rec = yaml.safe_load((ws / "workspace.yaml").read_text())
    assert rec["label"] == "!!!" and rec["name"] == "PA_Windows_Lifecycle_Caf"
    assert "reserved" in manager.sync_self_display_name("host")
    assert yaml.safe_load((ws / "workspace.yaml").read_text())["label"] == "!!!"
    # The id (dir, URL slug, data scope) never moves.
    assert yaml.safe_load((ws / "workspace.yaml").read_text())["id"] == s["id"]


@pytest.mark.parametrize(
    "raw,slug",
    [
        ("Merchant Bot", "Merchant_Bot"),
        ("Blood Bowl Coach", "Blood_Bowl_Coach"),
        ("  padded  ", "padded"),
        ("a//b??c", "a_b_c"),  # runs of junk collapse to ONE separator, not one each
        ("--edges__", "edges"),
        ("keep-me_1", "keep-me_1"),  # already legal → untouched
        ("!!!", ""),  # nothing usable survives
        ("", ""),
    ],
)
def test_slugify_display(raw, slug):
    """`identity.name` is free-form; a workspace record's `name` is the [A-Za-z0-9_-]
    addressing handle (the switcher renders the verbatim `label` since #2520). The
    coercion has to be boring and predictable — it's what CLI/control-plane calls accept."""
    assert manager._slugify_display(raw) == slug


def test_sync_self_display_name_noop_on_host(root, tmp_path, monkeypatch):
    """A host/standalone instance root carries no workspace.yaml — nothing to keep in step,
    and the sync must not conjure one (that record is the 'I am a member' signal, #1708)."""
    host_root = tmp_path / "host"
    host_root.mkdir()
    monkeypatch.setattr("infra.paths.instance_paths", lambda: type("P", (), {"instance_root": host_root})())
    assert manager.sync_self_display_name("anything") is None
    assert not (host_root / "workspace.yaml").exists()
    assert manager.is_workspace_member() is False


def test_from_config_clones_and_restamps(root, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "langgraph-config.yaml").write_text(
        "identity: { name: orig }\ninstance: { id: orig }\nmodel: { name: keep-me }\n"
    )
    (src / "secrets.yaml").write_text("model: { api_key: k }\n")
    s = manager.create("clone", from_config=str(src), shared_skills=True)
    cfg = yaml.safe_load((root / s["id"] / "config" / "langgraph-config.yaml").read_text())
    assert cfg["identity"]["name"] == "clone" and cfg["instance"]["id"] == s["id"]
    assert cfg["model"]["name"] == "keep-me"  # other config preserved
    assert cfg["skills"]["shared"] is True
    assert (root / s["id"] / "config" / "secrets.yaml").exists()  # secrets cloned too


def test_bad_name_rejected(root):
    with pytest.raises(manager.WorkspaceError):
        manager.create("bad name")


def test_root_override_wins(root):
    """``PROTOAGENT_WORKSPACES_DIR`` is an explicit override — used verbatim (the
    ``root`` fixture sets it), regardless of instance."""
    assert manager.workspaces_root() == root


def test_root_is_instance_scoped(tmp_path, monkeypatch):
    """ADR 0004: a scoped instance owns its own workspaces root (``instance_root/
    workspaces``, and so its own fleet.json) — two co-located hubs must not share one
    fleet registry. Scope comes from the instance root now, not a scope_leaf knob."""
    import infra.paths as paths

    monkeypatch.delenv("PROTOAGENT_WORKSPACES_DIR", raising=False)
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(tmp_path))
    monkeypatch.setenv("PROTOAGENT_INSTANCE", "roxy")
    paths.reset_instance_paths()
    scoped = manager.workspaces_root()
    assert scoped == tmp_path / "roxy" / "workspaces"

    monkeypatch.setenv("PROTOAGENT_INSTANCE", "other")
    paths.reset_instance_paths()
    assert manager.workspaces_root() != scoped  # siblings don't share


def test_fleet_state_follows_scoped_root(tmp_path, monkeypatch):
    """fleet.json lives under the scoped root — a scoped hub's registry is its own."""
    import infra.paths as paths
    from graph.fleet import supervisor

    monkeypatch.delenv("PROTOAGENT_WORKSPACES_DIR", raising=False)
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(tmp_path))
    monkeypatch.setenv("PROTOAGENT_INSTANCE", "roxy")
    paths.reset_instance_paths()
    assert supervisor._state_path() == manager.workspaces_root() / "fleet.json"
    assert "roxy" in supervisor._state_path().parts


# ── bundle auto-enable on create (#1346) ──────────────────────────────────────
def _seed_config(ws, enabled=("delegates",)):
    """Write a minimal workspace config with the given plugins.enabled list."""
    ws.mkdir(parents=True, exist_ok=True)
    cfg = ws / "langgraph-config.yaml"
    cfg.write_text(f"plugins:\n  enabled: [{', '.join(enabled)}]\n")
    return cfg


def test_enable_installed_honors_bundle_curated_subset(root):
    """A bundle's curated `enabled` subset is what gets turned on — not every member —
    and `delegates` from the template is preserved."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "plugins": [{"id": "a"}, {"id": "b"}, {"id": "extra"}],
                "bundles": [{"id": "stack", "plugins": ["a", "b", "extra"], "enabled": ["a", "b"]}],
            }
        )
    )
    added = manager._enable_installed_in_config(cfg, ws / "plugins.lock")
    assert added == ["a", "b"]
    enabled = yaml.safe_load(cfg.read_text())["plugins"]["enabled"]
    assert enabled == ["delegates", "a", "b"]  # delegates kept, curated subset added, `extra` left off


def test_enable_installed_falls_back_to_all_members(root):
    """A bundle with no curated `enabled` list enables every installed member."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(
        json.dumps({"plugins": [{"id": "a"}, {"id": "b"}], "bundles": [{"id": "stack", "plugins": ["a", "b"]}]})
    )
    added = manager._enable_installed_in_config(cfg, ws / "plugins.lock")
    assert added == ["a", "b"]
    assert yaml.safe_load(cfg.read_text())["plugins"]["enabled"] == ["delegates", "a", "b"]


def test_enable_installed_bare_plugin_no_bundle(root):
    """A single-plugin install (no bundle record) enables that plugin."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(json.dumps({"plugins": [{"id": "solo"}]}))
    added = manager._enable_installed_in_config(cfg, ws / "plugins.lock")
    assert added == ["solo"]
    assert yaml.safe_load(cfg.read_text())["plugins"]["enabled"] == ["delegates", "solo"]


def test_enable_installed_idempotent_and_missing_lock(root):
    """Already-enabled ids aren't duplicated; a missing lock is a no-op."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws, enabled=("delegates", "a"))
    assert manager._enable_installed_in_config(cfg, ws / "nope.lock") == []  # no lock → no change
    (ws / "plugins.lock").write_text(json.dumps({"bundles": [{"id": "s", "enabled": ["a"]}]}))
    assert manager._enable_installed_in_config(cfg, ws / "plugins.lock") == []  # already on
    assert yaml.safe_load(cfg.read_text())["plugins"]["enabled"] == ["delegates", "a"]


# ── bundle config defaults on create (#1350) ──────────────────────────────────
def test_apply_bundle_config_defaults_seeds_unset_keys(root):
    """A bundle's recommended config defaults land in the workspace config, filling only
    keys the operator hasn't set (a fresh workspace, so everything is unset)."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    cfg.write_text(cfg.read_text() + "agent_browser:\n  panel_mode: compact\n")  # operator pre-set
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "stack",
                        "config": {"agent_browser": {"panel_mode": "full", "timeout": 30}, "board": {"theme": "dark"}},
                    }
                ]
            }
        )
    )
    overlay = manager._apply_bundle_config_defaults(cfg, ws / "plugins.lock")
    assert overlay == {"agent_browser": {"timeout": 30}, "board": {"theme": "dark"}}
    doc = yaml.safe_load(cfg.read_text())
    assert doc["agent_browser"] == {"panel_mode": "compact", "timeout": 30}  # operator value kept, default added
    assert doc["board"] == {"theme": "dark"}  # brand-new section seeded


def test_apply_bundle_config_defaults_seeds_core_chat_starter_prompts(root):
    """A bundle's `config:` seeds CORE sections too: `chat.starter_prompts` /
    `chat.show_starter_prompts` reach a new agent's config as defaults, an operator-preset
    chat value is kept, and the result parses into the LangGraphConfig chat fields."""
    import json

    from graph.config import LangGraphConfig

    prompts = [
        {"label": "Triage the board", "prompt": "Walk the board and tell me what's blocked."},
        {"label": "Draft a release note", "prompt": "Summarise what merged.", "note": "Reads git history"},
    ]
    lock = {"bundles": [{"id": "stack", "config": {"chat": {"show_starter_prompts": False, "starter_prompts": prompts}}}]}

    # Fresh workspace — both keys are seeded.
    ws = root / "fresh"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(json.dumps(lock))
    overlay = manager._apply_bundle_config_defaults(cfg, ws / "plugins.lock")
    assert overlay == {"chat": {"show_starter_prompts": False, "starter_prompts": prompts}}
    doc = yaml.safe_load(cfg.read_text())
    assert doc["chat"] == {"show_starter_prompts": False, "starter_prompts": prompts}
    parsed = LangGraphConfig.from_dict(doc)
    assert parsed.chat_show_starter_prompts is False
    assert parsed.chat_starter_prompts == prompts

    # Operator pre-set the toggle on — it wins; the bundle's list still fills the gap.
    ws = root / "preset"
    cfg = _seed_config(ws)
    cfg.write_text(cfg.read_text() + "chat:\n  show_starter_prompts: true\n")
    (ws / "plugins.lock").write_text(json.dumps(lock))
    overlay = manager._apply_bundle_config_defaults(cfg, ws / "plugins.lock")
    assert overlay == {"chat": {"starter_prompts": prompts}}
    doc = yaml.safe_load(cfg.read_text())
    assert doc["chat"] == {"show_starter_prompts": True, "starter_prompts": prompts}
    parsed = LangGraphConfig.from_dict(doc)
    assert parsed.chat_show_starter_prompts is True
    assert parsed.chat_starter_prompts == prompts


def test_apply_bundle_config_defaults_noop_without_config(root):
    """A bundle with no `config:` block (or a missing lock) writes nothing."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    before = cfg.read_text()
    assert manager._apply_bundle_config_defaults(cfg, ws / "nope.lock") == {}
    (ws / "plugins.lock").write_text(json.dumps({"bundles": [{"id": "stack", "plugins": ["a"]}]}))
    assert manager._apply_bundle_config_defaults(cfg, ws / "plugins.lock") == {}
    assert cfg.read_text() == before  # untouched


# ── bundle MCP servers on create (ADR 0083 D5, #2011) ─────────────────────────
def test_apply_bundle_mcp_servers_seeds_and_resolves_inputs(root, monkeypatch):
    """A bundle's `mcp:` templates land in `mcp.servers` with `${input}` filled from the
    seed-time env (or a `default`), and `mcp.enabled` flipped on."""
    import json

    monkeypatch.setenv("GITHUB_MCP_TOKEN", "ghp_secret")
    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "stack",
                        "mcp": [
                            {
                                "template": {
                                    "name": "github",
                                    "transport": "http",
                                    "url": "https://api.githubcopilot.com/mcp/",
                                    "headers": {"Authorization": "Bearer ${token}"},
                                },
                                "inputs": [{"key": "token", "env": "GITHUB_MCP_TOKEN", "required": True}],
                            },
                            {
                                "template": {
                                    "name": "fs",
                                    "transport": "stdio",
                                    "command": "npx",
                                    "args": ["-y", "server-filesystem", "${path}"],
                                },
                                "inputs": [{"key": "path", "default": "/tmp/work", "required": True}],
                            },
                        ],
                    }
                ]
            }
        )
    )
    added = manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock")
    assert added == ["github", "fs"]
    doc = yaml.safe_load(cfg.read_text())
    assert doc["mcp"]["enabled"] is True
    by_name = {s["name"]: s for s in doc["mcp"]["servers"]}
    assert by_name["github"]["headers"]["Authorization"] == "Bearer ghp_secret"
    assert by_name["fs"]["args"] == ["-y", "server-filesystem", "/tmp/work"]
    assert "enabled" not in by_name["github"]  # fully resolved → left on


def test_apply_bundle_mcp_servers_disables_unresolved_required(root, monkeypatch):
    """A required `${input}` with no env value or default → the server is seeded but
    `enabled: false` (visible-but-inert), never dropped and never booted half-templated."""
    import json

    monkeypatch.delenv("GITHUB_MCP_TOKEN", raising=False)
    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "stack",
                        "mcp": [
                            {
                                "template": {
                                    "name": "github",
                                    "transport": "http",
                                    "url": "https://api.githubcopilot.com/mcp/",
                                    "headers": {"Authorization": "Bearer ${token}"},
                                },
                                "inputs": [
                                    {"key": "token", "env": "GITHUB_MCP_TOKEN", "required": True, "secret": True}
                                ],
                            }
                        ],
                    }
                ]
            }
        )
    )
    added = manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock")
    assert added == ["github"]
    gh = yaml.safe_load(cfg.read_text())["mcp"]["servers"][0]
    assert gh["enabled"] is False  # inert until the operator supplies the secret
    assert gh["headers"]["Authorization"] == "Bearer "  # placeholder blanked, not left literal


def test_apply_bundle_mcp_servers_unions_by_name_no_clobber(root):
    """A server name already present in the config wins — the bundle never overwrites it."""
    import json

    ws = root / "agent"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = ws / "langgraph-config.yaml"
    cfg.write_text(
        "mcp:\n  enabled: true\n  servers:\n    - {name: fs, transport: stdio, command: /usr/local/bin/mine}\n"
    )
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "stack",
                        "mcp": [
                            {"template": {"name": "fs", "transport": "stdio", "command": "npx"}},
                            {"template": {"name": "new", "transport": "stdio", "command": "npx"}},
                        ],
                    }
                ]
            }
        )
    )
    added = manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock")
    assert added == ["new"]  # `fs` already present → skipped
    by_name = {s["name"]: s for s in yaml.safe_load(cfg.read_text())["mcp"]["servers"]}
    assert by_name["fs"]["command"] == "/usr/local/bin/mine"  # operator entry untouched
    assert by_name["new"]["command"] == "npx"


def test_apply_bundle_mcp_servers_noop_without_mcp(root):
    """A bundle with no `mcp:` block (or a missing lock) writes nothing."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    before = cfg.read_text()
    assert manager._apply_bundle_mcp_servers(cfg, ws / "nope.lock") == []
    (ws / "plugins.lock").write_text(json.dumps({"bundles": [{"id": "stack", "plugins": ["a"]}]}))
    assert manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock") == []
    assert cfg.read_text() == before  # untouched


# ── operator-supplied MCP inputs on create (#2041) ────────────────────────────
def _gh_mcp_lock():
    """A lock declaring one GitHub MCP template whose ${token} fills from an env var."""
    import json

    return json.dumps(
        {
            "bundles": [
                {
                    "id": "stack",
                    "mcp": [
                        {
                            "template": {
                                "name": "github",
                                "transport": "http",
                                "url": "https://api.githubcopilot.com/mcp/",
                                "headers": {"Authorization": "Bearer ${token}"},
                            },
                            "inputs": [{"key": "token", "env": "GITHUB_MCP_TOKEN", "required": True}],
                        }
                    ],
                }
            ]
        }
    )


def test_apply_bundle_mcp_servers_operator_input_seeds_enabled(root, monkeypatch):
    """An operator-supplied input fills the required ${token} and the server seeds ENABLED —
    even with no env var — replacing the env-only → disabled fallback."""
    monkeypatch.delenv("GITHUB_MCP_TOKEN", raising=False)
    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(_gh_mcp_lock())
    added = manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock", {"token": "ghp_operator"})
    assert added == ["github"]
    gh = yaml.safe_load(cfg.read_text())["mcp"]["servers"][0]
    assert "enabled" not in gh  # required input filled by the operator → left ENABLED
    assert gh["headers"]["Authorization"] == "Bearer ghp_operator"


def test_apply_bundle_mcp_servers_operator_input_beats_env(root, monkeypatch):
    """An operator input wins over the seed-time env var for the same key."""
    monkeypatch.setenv("GITHUB_MCP_TOKEN", "from_env")
    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(_gh_mcp_lock())
    manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock", {"token": "from_operator"})
    gh = yaml.safe_load(cfg.read_text())["mcp"]["servers"][0]
    assert gh["headers"]["Authorization"] == "Bearer from_operator"


def test_apply_bundle_mcp_servers_no_input_still_disables_required(root, monkeypatch):
    """No operator inputs + no env value → the required input stays unresolved and the server
    lands `enabled: false`, exactly as before (#2041 leaves the env-only fallback intact)."""
    monkeypatch.delenv("GITHUB_MCP_TOKEN", raising=False)
    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(_gh_mcp_lock())
    manager._apply_bundle_mcp_servers(cfg, ws / "plugins.lock", {})  # no operator inputs
    gh = yaml.safe_load(cfg.read_text())["mcp"]["servers"][0]
    assert gh["enabled"] is False


# ── operator-supplied secrets on create (#2041) ───────────────────────────────
def _secrets_lock():
    """A lock declaring two bundle secrets under section `devkit`."""
    import json

    return json.dumps(
        {
            "bundles": [
                {
                    "id": "devkit",
                    "secrets": [
                        {"key": "openai_api_key", "label": "OpenAI API Key", "secret": True, "required": True},
                        {"key": "extra_token", "label": "Extra", "secret": True},
                    ],
                }
            ]
        }
    )


def test_apply_bundle_secrets_writes_declared_under_bundle_section(root):
    """Operator values for the bundle's DECLARED secrets land in the member's secrets.yaml
    nested under the bundle's section (its id), 0600, merged with a pre-existing sibling."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "secrets.yaml").write_text("model:\n  api_key: keep-me\n")  # pre-existing sibling secret
    (ws / "plugins.lock").write_text(_secrets_lock())
    written = manager._apply_bundle_secrets(
        cfg,
        ws / "plugins.lock",
        [
            {"key": "openai_api_key", "value": "sk-live"},
            {"key": "undeclared", "value": "nope"},  # not declared by the bundle → ignored
            {"key": "extra_token", "value": ""},  # blank value → ignored
        ],
    )
    assert written == ["openai_api_key"]
    doc = yaml.safe_load((ws / "secrets.yaml").read_text())
    assert doc["devkit"] == {"openai_api_key": "sk-live"}  # nested under the bundle section
    assert doc["model"] == {"api_key": "keep-me"}  # merge-not-clobber
    assert_owner_only(ws / "secrets.yaml")  # owner-only (0o600 POSIX / ACL Windows)


def test_apply_bundle_secrets_never_reads_host_environ(root, monkeypatch):
    """Security: values come from the operator only. A declared secret with a matching HOST env
    var is NOT auto-seeded — only what the operator explicitly passes is written."""
    monkeypatch.setenv("OPENAI_API_KEY", "host-secret-must-not-leak")
    ws = root / "agent"
    cfg = _seed_config(ws)
    import json

    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "devkit",
                        "secrets": [
                            {"key": "openai_api_key", "env": "OPENAI_API_KEY", "required": True},
                            {"key": "other", "required": True},
                        ],
                    }
                ]
            }
        )
    )
    written = manager._apply_bundle_secrets(cfg, ws / "plugins.lock", [{"key": "other", "value": "v"}])
    assert written == ["other"]
    body = (ws / "secrets.yaml").read_text()
    assert yaml.safe_load(body) == {"devkit": {"other": "v"}}  # openai_api_key NOT auto-filled
    assert "host-secret-must-not-leak" not in body


def test_apply_bundle_secrets_noop_paths(root):
    """No operator secrets, a bundle that declares none, or a missing lock all write nothing."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    # empty operator list → early no-op (never touches the lock/file)
    assert manager._apply_bundle_secrets(cfg, ws / "plugins.lock", []) == []
    # missing lock
    assert manager._apply_bundle_secrets(cfg, ws / "nope.lock", [{"key": "x", "value": "y"}]) == []
    # a bundle that declares no secrets
    (ws / "plugins.lock").write_text(json.dumps({"bundles": [{"id": "stack", "plugins": ["a"]}]}))
    assert manager._apply_bundle_secrets(cfg, ws / "plugins.lock", [{"key": "x", "value": "y"}]) == []
    assert not (ws / "secrets.yaml").exists()  # nothing written


# ── bundle config_inputs on create (#2934) ────────────────────────────────────
def _config_inputs_lock(ws):
    """A lock whose bundle declares one prompt of each interesting shape: a required
    string, a boolean with a default, and an optional delegate."""
    import json

    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "stack",
                        "config_inputs": [
                            {"key": "board.repo", "label": "Board repo", "type": "string", "required": True},
                            {"key": "board.auto_merge", "label": "Auto merge", "type": "boolean", "default": False},
                            {"key": "acp.default_delegate", "label": "Delegate", "type": "delegate"},
                        ],
                    }
                ]
            }
        )
    )
    return ws / "plugins.lock"


def test_apply_bundle_config_inputs_writes_declared_dotted_keys(root):
    """Operator answers land at the declared dotted paths (sections created as needed),
    coerced to the declared type; an UNDECLARED key is ignored — the operator can't
    smuggle an arbitrary config path. Unanswered inputs fall back to their default
    (auto_merge) or write nothing (delegate)."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _config_inputs_lock(ws)
    written = manager._apply_bundle_config_inputs(cfg, lock, {"board.repo": "org/repo", "sneaky.path": "x"})
    assert sorted(written) == ["board.auto_merge", "board.repo"]  # answer + defaulted toggle
    doc = yaml.safe_load(cfg.read_text())
    assert doc["board"] == {"repo": "org/repo", "auto_merge": False}
    assert "sneaky" not in doc and "acp" not in doc


def test_apply_bundle_config_inputs_default_never_clobbers_but_answer_wins(root):
    """With no operator answer the declared default fills only an ABSENT key; an
    explicit answer overwrites — the operator just typed it for this install. A
    boolean answer arrives as a wire bool or a form "true"/"false" string alike."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    cfg.write_text(cfg.read_text() + "board:\n  repo: kept/repo\n  auto_merge: true\n")
    lock = _config_inputs_lock(ws)
    assert manager._apply_bundle_config_inputs(cfg, lock, {}) == []  # defaults lose to live values
    assert yaml.safe_load(cfg.read_text())["board"] == {"repo": "kept/repo", "auto_merge": True}
    written = manager._apply_bundle_config_inputs(cfg, lock, {"board.auto_merge": "false"})
    assert written == ["board.auto_merge"]
    assert yaml.safe_load(cfg.read_text())["board"]["auto_merge"] is False


def test_apply_bundle_config_inputs_noop_and_guard_paths(root):
    """Missing lock, no declarations, a blank answer with no default, and a scalar
    sitting mid-path all write nothing — the config is left untouched."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    before = cfg.read_text()
    assert manager._apply_bundle_config_inputs(cfg, ws / "nope.lock", {"a.b": "x"}) == []
    (ws / "plugins.lock").write_text(json.dumps({"bundles": [{"id": "stack", "plugins": ["a"]}]}))
    assert manager._apply_bundle_config_inputs(cfg, ws / "plugins.lock", {"a.b": "x"}) == []
    assert cfg.read_text() == before
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "stack",
                        "config_inputs": [
                            {"key": "board.repo", "label": "Repo", "type": "string"},
                            {"key": "other.key", "label": "Other", "type": "string"},
                        ],
                    }
                ]
            }
        )
    )
    # a scalar where the declared section should be: never clobbered with a dict
    cfg.write_text(before + "board: compact\n")
    assert manager._apply_bundle_config_inputs(cfg, ws / "plugins.lock", {"board.repo": "org/x"}) == []
    assert yaml.safe_load(cfg.read_text())["board"] == "compact"
    # a blank answer with no declared default writes nothing
    assert manager._apply_bundle_config_inputs(cfg, ws / "plugins.lock", {"other.key": "   "}) == []
    assert "other" not in yaml.safe_load(cfg.read_text())


def test_server_argv_frozen_vs_source(monkeypatch):
    """The spawn prefix must adapt to the frozen desktop sidecar: there
    ``sys.executable`` IS the server entrypoint, and a ``-m server`` prefix dies at
    argparse with "unrecognized arguments" — created agents never booted in the
    desktop app (#1565 fallout)."""
    import sys

    assert manager._server_argv() == [sys.executable, "-m", "server"]  # source checkout
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert manager._server_argv() == [sys.executable]


def test_run_exec_frozen_argv(root, monkeypatch):
    """In a frozen build the member launches as ``<sidecar> --port …`` directly."""
    import sys

    manager.create("gamma")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _, argv = manager.run_exec("gamma", ["--ui", "none"])
    assert argv[0] == sys.executable and "-m" not in argv
    assert argv[1] == "--port" and argv[-2:] == ["--ui", "none"]


def test_is_workspace_member_detects_spawned_instance(root, monkeypatch):
    """#1708: a spawned member runs with ``PROTOAGENT_HOME=<ws>`` (run_exec), and the
    workspace registry record at that root is the marker — ``is_workspace_member()``
    is True exactly there, False for a hub/standalone instance root."""
    import infra.paths as paths

    s = manager.create("ava")
    ws = root / s["id"]

    # Standalone/hub: instance root without a workspace.yaml → not a member.
    monkeypatch.setenv("PROTOAGENT_HOME", str(root.parent / "standalone"))
    paths.reset_instance_paths()
    assert manager.is_workspace_member() is False

    # The member's own env (what run_exec wires): instance root IS the workspace dir.
    env, _ = manager.run_exec("ava", [])
    monkeypatch.setenv("PROTOAGENT_HOME", env["PROTOAGENT_HOME"])
    paths.reset_instance_paths()
    assert str(ws) == env["PROTOAGENT_HOME"]
    assert manager.is_workspace_member() is True


class TestRemoveKeepsDataUnlessPurged:
    """#2384 — the console offered an opt-in "Also purge its workspace data (irreversible)"
    switch, but `remove` rmtree'd the workspace either way. For a fleet member that dir IS its
    whole instance root (PROTOAGENT_HOME=<ws>): config, SOUL, chat checkpoints, knowledge,
    inbox, tasks. So leaving the switch OFF destroyed exactly the data it implied you kept."""

    def test_remove_retires_the_agent_and_keeps_every_byte(self, root):
        s = manager.create("ava")
        ws = root / s["id"]
        (ws / "checkpoints.db").write_bytes(b"a whole chat history")

        rep = manager.remove("ava")

        assert rep["removed"] == []  # nothing was deleted, and it says so
        assert ws.exists() and (ws / "checkpoints.db").read_bytes() == b"a whole chat history"
        assert (ws / "config" / "langgraph-config.yaml").exists()
        # Out of the fleet, though — that's what "remove" has to mean.
        assert manager.list_workspaces() == [] and manager._find(s["id"]) is None

    def test_a_retired_agent_can_be_brought_back(self, root):
        """Renaming the record aside IS the whole mechanism, so renaming it back is the whole
        undo — the point of keeping the data is being able to use it again."""
        s = manager.create("ava")
        ws = root / s["id"]
        manager.remove("ava")

        (ws / manager._RETIRED_RECORD).rename(ws / "workspace.yaml")
        back = manager._find(s["id"])
        assert back and back["name"] == "ava" and back["id"] == s["id"]

    def test_the_name_frees_up_so_a_replacement_can_reuse_it(self, root):
        """A retired agent must not keep squatting its display name — 'remove then recreate'
        is the flow this whole fix came out of."""
        first = manager.create("ava")
        manager.remove("ava")

        second = manager.create("ava")  # no collision
        assert second["id"] != first["id"] and (root / first["id"]).exists()

    def test_purge_deletes_the_workspace(self, root):
        s = manager.create("ava")
        assert manager.remove("ava", purge=True)["removed"] == ["workspace"]
        assert not (root / s["id"]).exists()

    def test_purge_resolves_the_legacy_data_scope_through_the_box_root(self, root, tmp_path, monkeypatch):
        """The legacy scope was hard-coded to `~/.protoagent/<id>`, ignoring
        PROTOAGENT_BOX_ROOT — so on the desktop app (box root under ~/Library/Application
        Support) the purge branch could never find anything to delete."""
        box = tmp_path / "box"
        monkeypatch.setattr("infra.paths.instance_paths", lambda: type("P", (), {"box_root": box})())
        s = manager.create("ava")
        legacy = box / s["id"]
        legacy.mkdir(parents=True)
        (legacy / "knowledge.db").write_bytes(b"x")

        assert manager.remove("ava", purge=True)["removed"] == ["workspace", "data"]
        assert not legacy.exists()

    def test_remove_still_rejects_an_unknown_workspace(self, root):
        with pytest.raises(manager.WorkspaceError):
            manager.remove("never-existed")


# ── #2583: a locked workspace is a retryable partial, not a 500 ───────────────


def _record_backoff(monkeypatch) -> list[float]:
    """Swap the real retry backoff (``_rmtree_resilient`` sleeps ~2s across its
    attempts) for a recorder, so the tests pin the schedule without waiting it out.
    The helper imports ``time`` locally, so the module attribute is the seam."""
    import time

    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


def test_purge_retries_a_transiently_locked_workspace(root, monkeypatch):
    """The Windows race: a member's handles can outlive its process by a moment, so the
    delete right after the stop loses. It must retry rather than fail the whole purge."""
    s = manager.create("alpha")
    ws = root / s["id"]
    calls = {"n": 0}
    real_rmtree = manager.shutil.rmtree

    def flaky(path, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(32, "The process cannot access the file because it is being used")
        return real_rmtree(path, **kw)

    monkeypatch.setattr(manager.shutil, "rmtree", flaky)
    slept = _record_backoff(monkeypatch)

    out = manager.remove("alpha", purge=True)

    assert out["removed"] == ["workspace"] and not ws.exists()
    assert calls["n"] == 2  # first attempt lost the race, second won
    assert slept == [0.2]  # it backed off once before the retry


def test_purge_reports_a_permanently_locked_workspace_as_busy(root, monkeypatch):
    """When it really won't go, the caller must learn WHICH half happened — the old code let
    the OSError escape and the endpoint answered a generic 500 after already stopping the
    member and clearing its record."""
    manager.create("alpha")
    calls = {"n": 0}

    def always_locked(path, **kw):
        calls["n"] += 1
        raise OSError(32, "The process cannot access the file because it is being used")

    monkeypatch.setattr(manager.shutil, "rmtree", always_locked)
    slept = _record_backoff(monkeypatch)

    with pytest.raises(manager.WorkspaceBusy) as excinfo:
        manager.remove("alpha", purge=True)

    assert calls["n"] == 5  # every attempt was made before giving up
    assert slept == pytest.approx([0.2, 0.4, 0.6, 0.8])  # with a growing backoff between them

    msg = str(excinfo.value)
    assert "IS stopped" in msg and "retry" in msg.lower()  # names the state + the way out
    assert isinstance(excinfo.value, manager.WorkspaceError)  # stays catchable as before


def test_purge_clears_a_read_only_file(root):
    """A read-only file makes rmtree raise on Windows even with nothing holding it. Real
    files, real chmod — no mocking, so this exercises the onexc handler itself."""
    import stat

    s = manager.create("alpha")
    ws = root / s["id"]
    locked = ws / "readonly.txt"
    locked.write_text("x")
    locked.chmod(stat.S_IREAD)

    assert manager.remove("alpha", purge=True)["removed"] == ["workspace"]
    assert not ws.exists()


# ── first-run hardening: required inputs, delegate copy, project registration ──
def _pm_lock(ws, *, project=True):
    """A lock shaped like the Project Manager archetype's Configure step: a required
    path (flagged `project`), a required delegate, an optional string, a toggle."""
    import json

    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "pm",
                        "config_inputs": [
                            {
                                "key": "board.repo",
                                "label": "Repo",
                                "type": "path",
                                "required": True,
                                "project": project,
                            },
                            {"key": "board.coder", "label": "Coder delegate", "type": "delegate", "required": True},
                            {"key": "gh.default_repo", "label": "GitHub repo", "type": "string"},
                            {"key": "board.loop_enabled", "label": "Loop", "type": "boolean", "default": False},
                        ],
                    }
                ]
            }
        )
    )
    return ws / "plugins.lock"


def _host_dir(tmp_path):
    """A host config dir with one acp delegate + its per-env secret."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text(
        "delegates:\n"
        "  - name: claude-code\n    type: acp\n    command: /abs/claude-agent-acp\n    workdir: /tmp/x\n"
        "  - name: peer\n    type: a2a\n    url: http://peer\n"
    )
    (host / "secrets.yaml").write_text(
        "delegate_secrets:\n  claude-code.env.ANTHROPIC_API_KEY: sk-host\n  peer.auth.token: t\n"
    )
    return host


def test_missing_required_config_inputs_after_apply(root):
    """A required input with no answer, no default, and no live value is reported; an
    answered one, or one the config already carried, is not. Blank answers count as
    missing (the helper never writes them)."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _pm_lock(ws)
    manager._apply_bundle_config_inputs(cfg, lock, {"board.repo": "  ", "board.coder": None})
    missing = manager.missing_required_config_inputs(cfg, lock)
    assert [m["key"] for m in missing] == ["board.repo", "board.coder"]
    assert missing[1]["label"] == "Coder delegate"
    manager._apply_bundle_config_inputs(cfg, lock, {"board.repo": str(ws), "board.coder": "claude-code"})
    assert manager.missing_required_config_inputs(cfg, lock) == []
    # No lock / no declarations → nothing is required.
    assert manager.missing_required_config_inputs(cfg, ws / "nope.lock") == []


def test_copy_host_delegates_carries_only_the_picked_entry_and_its_secrets(root, tmp_path):
    """The delegate the operator PICKED travels from the host registry into the member's
    own config + secrets overlay; the rest of the host roster does not; an unknown
    name and a missing host dir copy nothing."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _pm_lock(ws)
    host = _host_dir(tmp_path)
    assert manager.copy_host_delegates(cfg, lock, {"board.coder": "claude-code"}, str(host)) == ["claude-code"]
    doc = yaml.safe_load(cfg.read_text())
    assert [d["name"] for d in doc["delegates"]] == ["claude-code"]
    assert doc["delegates"][0]["command"] == "/abs/claude-agent-acp"
    sec = yaml.safe_load((ws / "secrets.yaml").read_text())
    assert sec["delegate_secrets"] == {"claude-code.env.ANTHROPIC_API_KEY": "sk-host"}
    assert_owner_only(ws / "secrets.yaml")
    # Idempotent: a second copy replaces, never duplicates.
    manager.copy_host_delegates(cfg, lock, {"board.coder": "claude-code"}, str(host))
    assert len(yaml.safe_load(cfg.read_text())["delegates"]) == 1
    assert manager.copy_host_delegates(cfg, lock, {"board.coder": "ghost"}, str(host)) == []
    assert manager.copy_host_delegates(cfg, lock, {"board.coder": "claude-code"}, None) == []


def test_register_project_inputs_registers_checkout_and_scopes_onboarding(root, tmp_path, monkeypatch):
    """A `project: true` path input becomes a `projects:` entry (name = dir name,
    GitHub slug from the origin remote, read-only) and — only when the operator has no
    `onboarding:` section — enables onboarding rooted at the checkout's PARENT. An
    existing entry for the path and an explicit onboarding section are left alone."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _pm_lock(ws)
    repo = tmp_path / "dev" / "ORBIS"
    repo.mkdir(parents=True)
    monkeypatch.setattr(manager, "github_slug_for_checkout", lambda p: "protoLabsAI/ORBIS" if p == repo else "")
    manager._apply_bundle_config_inputs(cfg, lock, {"board.repo": str(repo), "board.coder": "x"})
    assert manager.register_project_inputs(cfg, lock) == [str(repo)]
    doc = yaml.safe_load(cfg.read_text())
    assert doc["projects"] == [{"name": "ORBIS", "path": str(repo), "github": "protoLabsAI/ORBIS", "write": False}]
    assert doc["onboarding"] == {"enabled": True, "root": str(repo.parent), "allow": ["github.com/protoLabsAI/ORBIS"]}
    # Re-running registers nothing new and never touches onboarding again.
    doc["onboarding"] = {"enabled": False}
    cfg.write_text(yaml.safe_dump(doc))
    assert manager.register_project_inputs(cfg, lock) == []
    assert yaml.safe_load(cfg.read_text())["onboarding"] == {"enabled": False}
    # Not flagged `project` → no registry side effect.
    ws2 = root / "agent2"
    cfg2 = _seed_config(ws2)
    lock2 = _pm_lock(ws2, project=False)
    manager._apply_bundle_config_inputs(cfg2, lock2, {"board.repo": str(repo), "board.coder": "x"})
    assert manager.register_project_inputs(cfg2, lock2) == []
    assert "projects" not in yaml.safe_load(cfg2.read_text())


def test_github_slug_for_checkout_parses_origin(tmp_path):
    """ssh + https remotes parse to owner/name; a non-repo dir yields ''."""
    import subprocess

    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:protoLabsAI/ORBIS.git"], check=True
    )
    assert manager.github_slug_for_checkout(repo) == "protoLabsAI/ORBIS"
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "https://github.com/acme/thing"], check=True)
    assert manager.github_slug_for_checkout(repo) == "acme/thing"
    assert manager.github_slug_for_checkout(tmp_path / "nope") == ""
    # A look-alike host is NOT GitHub.
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "https://mygithub.com/a/b"], check=True)
    assert manager.github_slug_for_checkout(repo) == ""


def test_overlay_model_copies_secrets_owner_only(root, tmp_path):
    """The inherited host overlay lands 0600 on the member (copyfile drops the mode)."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: m\n  provider: openai\n")
    (host / "secrets.yaml").write_text("model:\n  api_key: sk-host\n")
    (host / "secrets.yaml").chmod(0o644)
    rec = manager.create("kid", inherit_model=str(host))
    assert_owner_only(root / rec["id"] / "config" / "secrets.yaml")


def test_overlay_model_carries_complete_connections_without_blank_agent_state(root, tmp_path, monkeypatch):
    """A sister gets the provider registry, gateway keys, and protoAgent OAuth login,
    but not the source agent's capabilities, identity, or unrelated credentials."""
    from graph.providers import oauth

    box = tmp_path / "box"
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text(
        "identity:\n  name: Host\n"
        "model:\n  name: chatgpt:gpt-5-codex\n  api_key: stale-inline-model\n"
        "providers:\n"
        "  - id: gateway\n    type: openai-compat\n    base_url: https://gateway.example/v1\n"
        "    api_key: stale-inline-gateway\n"
        "  - id: local\n    type: openai-compat\n    base_url: http://localhost:8000/v1\n"
        "    api_key: sk-local-inline\n"
        "  - id: dupe\n    type: openai-compat\n    base_url: https://first.example/v1\n"
        "    api_key: sk-first-inline\n"
        "  - id: dupe\n    type: openai-compat\n    base_url: https://second.example/v1\n"
        "    api_key: sk-wrong-last\n"
        "  - id: blankdupe\n    type: openai-compat\n    base_url: https://blank-first.example/v1\n"
        "  - id: blankdupe\n    type: openai-compat\n    base_url: https://keyed-second.example/v1\n"
        "    api_key: sk-must-not-cross\n"
        "  - id: chatgpt\n    type: openai-codex\n"
        "plugins:\n  enabled: [github]\n"
        "skills:\n  shared: true\n"
    )
    (host / "secrets.yaml").write_text(
        "model:\n  api_key: sk-legacy\n"
        "providers:\n  gateway: sk-gateway\n"
        "delegate_secrets:\n  coder.auth.token: do-not-copy\n"
        "github:\n  token: do-not-copy\n"
    )
    codex = '{"tokens":{"access_token":"oauth-host","refresh_token":"refresh-host"}}'
    claude = '{"access_token":"claude-host","refresh_token":"claude-refresh"}'
    (host / "codex-oauth.json").write_text(codex)
    (host / "anthropic-oauth.json").write_text(claude)

    rec = manager.create("sister", inherit_model=str(host))
    cfg_dir = root / rec["id"] / "config"
    cfg = yaml.safe_load((cfg_dir / "langgraph-config.yaml").read_text())

    assert cfg["identity"]["name"] == "sister"
    assert cfg["plugins"]["enabled"] == ["delegates"]
    assert "skills" not in cfg
    assert cfg["model"] == {"name": "chatgpt:gpt-5-codex"}
    assert cfg["providers"] == [
        {"id": "gateway", "type": "openai-compat", "base_url": "https://gateway.example/v1"},
        {"id": "local", "type": "openai-compat", "base_url": "http://localhost:8000/v1"},
        {"id": "dupe", "type": "openai-compat", "base_url": "https://first.example/v1"},
        {"id": "dupe", "type": "openai-compat", "base_url": "https://second.example/v1"},
        {"id": "blankdupe", "type": "openai-compat", "base_url": "https://blank-first.example/v1"},
        {"id": "blankdupe", "type": "openai-compat", "base_url": "https://keyed-second.example/v1"},
        {"id": "chatgpt", "type": "openai-codex"},
    ]
    assert yaml.safe_load((cfg_dir / "secrets.yaml").read_text()) == {
        "model": {"api_key": "sk-legacy"},
        "providers": {"gateway": "sk-gateway", "local": "sk-local-inline", "dupe": "sk-first-inline"},
    }
    assert_owner_only(cfg_dir / "secrets.yaml")

    # OAuth is shared through one box-level store, never copied into the member:
    # mutable/single-use refresh tokens cannot safely have two owners.
    assert not (cfg_dir / "codex-oauth.json").exists()
    assert not (cfg_dir / "anthropic-oauth.json").exists()
    assert not (host / "codex-oauth.json").exists()
    assert not (host / "anthropic-oauth.json").exists()
    assert (box / "codex-oauth.json").read_text() == codex
    assert (box / "anthropic-oauth.json").read_text() == claude
    assert oauth._codex_store_path(type("Paths", (), {"config_dir": cfg_dir})()) == box / "codex-oauth.json"
    assert oauth._anthropic_store_path(type("Paths", (), {"config_dir": cfg_dir})()) == box / "anthropic-oauth.json"
    assert_owner_only(box / "codex-oauth.json")
    assert_owner_only(box / "anthropic-oauth.json")


def test_overlay_model_uses_effective_host_scoped_model_and_providers(root, tmp_path, monkeypatch):
    """Fleet inheritance reads the source's canonical Host⊕Agent document: a box-only
    model/provider registry must replace the sister template's local gateway default."""
    from infra.paths import reset_instance_paths

    box = tmp_path / "box"
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    monkeypatch.setenv("PROTOAGENT_HOST_CONFIG", str(box / "host-config.yaml"))
    reset_instance_paths()
    box.mkdir()
    (box / "host-config.yaml").write_text(
        "model:\n  name: box-gateway:box/model\n"
        "providers:\n"
        "  - id: box-gateway\n    type: openai-compat\n    base_url: https://box.example/v1\n"
    )
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("identity:\n  name: Host\n")
    (host / "secrets.yaml").write_text("providers:\n  box-gateway: sk-box\n")

    rec = manager.create("sister", inherit_model=str(host))
    cfg_dir = root / rec["id"] / "config"
    cfg = yaml.safe_load((cfg_dir / "langgraph-config.yaml").read_text())

    assert cfg["model"]["name"] == "box-gateway:box/model"
    assert cfg["providers"] == [{"id": "box-gateway", "type": "openai-compat", "base_url": "https://box.example/v1"}]
    assert yaml.safe_load((cfg_dir / "secrets.yaml").read_text()) == {"providers": {"box-gateway": "sk-box"}}


def test_overlay_model_blank_secret_values_preserve_inline_legacy_keys(root, tmp_path):
    """Runtime resolves ``nonblank secret or inline``; inheritance must not let blank
    overlay placeholders erase a working inline model/provider credential."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text(
        "model:\n  name: gateway:model\n  api_key: sk-inline-model\n"
        "providers:\n"
        "  - id: gateway\n    type: openai-compat\n    base_url: https://gateway.example/v1\n"
        "    api_key: sk-inline-provider\n"
    )
    (host / "secrets.yaml").write_text('model:\n  api_key: ""\nproviders:\n  gateway: ""\n')

    rec = manager.create("sister", inherit_model=str(host))
    cfg_dir = root / rec["id"] / "config"
    cfg = yaml.safe_load((cfg_dir / "langgraph-config.yaml").read_text())
    secrets = yaml.safe_load((cfg_dir / "secrets.yaml").read_text())

    assert "api_key" not in cfg["model"] and "api_key" not in cfg["providers"][0]
    assert secrets == {
        "model": {"api_key": "sk-inline-model"},
        "providers": {"gateway": "sk-inline-provider"},
    }


def test_overlay_model_save_failure_cleans_partial_workspace(root, tmp_path, monkeypatch):
    """Inheritance I/O failures are controlled refusals and remove the pre-record
    workspace instead of leaving an orphan directory that blocks or confuses retries."""
    from graph import config_io

    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: gateway:model\n")
    monkeypatch.setattr(config_io, "save_yaml_doc", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(manager.WorkspaceError, match="could not inherit"):
        manager.create("sister", inherit_model=str(host))

    assert manager.list_workspaces() == []
    assert not root.exists() or list(root.iterdir()) == []


def _codex_store_doc(account: str, exp: float, refresh: str) -> str:
    """A Codex store shaped like the real one: an account id + expiry the promotion
    guard can read out of the access-token JWT, and a distinct refresh token so two
    docs for the SAME account still differ byte-for-byte the way real ones do."""
    import base64
    import json

    def seg(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"exp": exp, "https://api.openai.com/auth": {"chatgpt_account_id": account}}
    jwt = ".".join([seg({"alg": "none"}), seg(claims), "sig"])
    return json.dumps({"tokens": {"access_token": jwt, "refresh_token": refresh}})


def test_overlay_model_dedupes_same_account_oauth_onto_the_fresher_store(root, tmp_path, monkeypatch):
    """Two rotations of ONE login are not a conflict. Every refresh rewrites the tokens,
    so a legacy override stops matching the box store byte-for-byte within minutes —
    comparing bytes made the sister uncreatable for exactly the operators this bridge
    exists to serve. The fresher store survives: a Codex refresh token is single-use, so
    keeping the older copy can strand the account."""
    box = tmp_path / "box"
    box.mkdir()
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    stale = _codex_store_doc("acct-1", 2_000_000_000, "rt-old")
    fresh = _codex_store_doc("acct-1", 2_000_009_999, "rt-new")
    (box / "codex-oauth.json").write_text(stale)
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: chatgpt:gpt-5-codex\n")
    (host / "codex-oauth.json").write_text(fresh)

    rec = manager.create("sister", inherit_model=str(host))

    assert not rec.get("warnings")
    assert not (host / "codex-oauth.json").exists()  # the override rejoined the shared store
    assert (box / "codex-oauth.json").read_text() == fresh


def test_overlay_model_keeps_the_box_store_when_it_is_the_fresher_copy(root, tmp_path, monkeypatch):
    """The same dedupe in the other direction — a stale override never rolls the
    machine-wide login back to an older, possibly already-burned refresh token."""
    box = tmp_path / "box"
    box.mkdir()
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    fresh = _codex_store_doc("acct-1", 2_000_009_999, "rt-new")
    (box / "codex-oauth.json").write_text(fresh)
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: chatgpt:gpt-5-codex\n")
    (host / "codex-oauth.json").write_text(_codex_store_doc("acct-1", 2_000_000_000, "rt-old"))

    manager.create("sister", inherit_model=str(host))

    assert not (host / "codex-oauth.json").exists()
    assert (box / "codex-oauth.json").read_text() == fresh


def test_overlay_model_defers_conflicting_box_oauth_instead_of_killing_the_create(root, tmp_path, monkeypatch):
    """A genuinely different account is reported, not fatal. Neither store is touched —
    so no machine-wide login is replaced and no single-use token is copied into a race —
    and the sister boots on the box login it would have resolved anyway. The old hard
    refusal was a dead end: its stated remedy (delete a hidden override, then re-run a
    device login) is not reachable from the console."""
    box = tmp_path / "box"
    box.mkdir()
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    theirs = _codex_store_doc("acct-2", 2_000_000_000, "rt-box")
    mine = _codex_store_doc("acct-1", 2_000_009_999, "rt-instance")
    (box / "codex-oauth.json").write_text(theirs)
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: chatgpt:gpt-5-codex\n")
    (host / "codex-oauth.json").write_text(mine)

    rec = manager.create("sister", inherit_model=str(host))

    assert [w for w in rec["warnings"] if "different account" in w]
    assert (box / "codex-oauth.json").read_text() == theirs
    assert (host / "codex-oauth.json").read_text() == mine
    assert [w["name"] for w in manager.list_workspaces()] == ["sister"]


def test_overlay_model_defers_unidentifiable_oauth_stores(root, tmp_path, monkeypatch):
    """Anthropic's opaque ``sk-ant-…`` pair carries no account id, so two divergent
    stores cannot be matched OR distinguished. Unknown is not the same as different:
    leave both alone and say so, rather than refusing to create the agent."""
    box = tmp_path / "box"
    box.mkdir()
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    (box / "anthropic-oauth.json").write_text('{"access_token":"sk-ant-oat01-box"}')
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: claude:sonnet\n")
    (host / "anthropic-oauth.json").write_text('{"access_token":"sk-ant-oat01-instance"}')

    rec = manager.create("sister", inherit_model=str(host))

    assert [w for w in rec["warnings"] if "no account id" in w]
    assert (box / "anthropic-oauth.json").read_text() == '{"access_token":"sk-ant-oat01-box"}'
    assert (host / "anthropic-oauth.json").read_text() == '{"access_token":"sk-ant-oat01-instance"}'


def test_overlay_model_preserves_explicit_oauth_disconnect(root, tmp_path, monkeypatch):
    """A residual local store beside a disconnect marker is not promoted or lent to
    a sister, which would silently reverse the operator's explicit intent."""
    box = tmp_path / "box"
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: chatgpt:gpt-5-codex\n")
    local_store = host / "codex-oauth.json"
    local_store.write_text('{"tokens":{"refresh_token":"instance"}}')
    (host / "oauth-disconnected.json").write_text('["openai-codex"]')

    with pytest.raises(manager.WorkspaceError, match="explicitly disconnected"):
        manager.create("sister", inherit_model=str(host))

    assert local_store.exists()
    assert not (box / "codex-oauth.json").exists()
    assert manager.list_workspaces() == []


def test_bundle_failure_does_not_transfer_oauth_ownership(root, tmp_path, monkeypatch):
    """OAuth transfer is the final create step: a bundle failure rolls back the new
    workspace without changing the source instance's credential scope."""
    box = tmp_path / "box"
    monkeypatch.setenv("PROTOAGENT_BOX_ROOT", str(box))
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: chatgpt:gpt-5-codex\n")
    local_store = host / "codex-oauth.json"
    local_store.write_text('{"tokens":{"refresh_token":"instance"}}')
    monkeypatch.setattr(
        manager, "_install_bundle_into", lambda ws, bundle, ref=None: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    with pytest.raises(RuntimeError, match="boom"):
        manager.create("sister", inherit_model=str(host), bundle="https://example.invalid/bundle")

    assert local_store.exists()
    assert not (box / "codex-oauth.json").exists()
    assert manager.list_workspaces() == []


def test_create_from_bundle_refuses_missing_required_input_and_cleans_up(root, tmp_path, monkeypatch):
    """The create path: a required Configure answer missing → WorkspaceError (→ 400)
    and the half-made workspace is removed, so a retry with the answer succeeds — and
    that retry carries the picked delegate into the member and registers the repo."""
    host = _host_dir(tmp_path)
    repo = tmp_path / "dev" / "proj"
    repo.mkdir(parents=True)
    monkeypatch.setattr(manager, "github_slug_for_checkout", lambda p: "acme/proj")

    def fake_install(ws, bundle, ref=None):
        _pm_lock(ws)
        return ["board"]

    monkeypatch.setattr(manager, "_install_bundle_into", fake_install)
    with pytest.raises(manager.WorkspaceError, match="Coder delegate \\(board.coder\\)"):
        manager.create(
            "pm", bundle="https://example/pm", config_inputs={"board.repo": str(repo)}, inherit_model=str(host)
        )
    assert not (root / "pm").exists()

    rec = manager.create(
        "pm",
        bundle="https://example/pm",
        config_inputs={"board.repo": str(repo), "board.coder": "claude-code"},
        inherit_model=str(host),
    )
    doc = yaml.safe_load((root / rec["id"] / "config" / "langgraph-config.yaml").read_text())
    assert doc["board"]["repo"] == str(repo) and doc["board"]["coder"] == "claude-code"
    assert [d["name"] for d in doc["delegates"]] == ["claude-code"]
    assert doc["projects"][0]["github"] == "acme/proj"
    assert doc["onboarding"] == {"enabled": True, "root": str(repo.parent), "allow": ["github.com/acme/proj"]}

    # A picked delegate the host does NOT have is refused too (the name alone would ship
    # the pre-fix broken member).
    with pytest.raises(manager.WorkspaceError, match="ghost"):
        manager.create(
            "pm2",
            bundle="https://example/pm",
            config_inputs={"board.repo": str(repo), "board.coder": "ghost"},
            inherit_model=str(host),
        )
    assert not (root / "pm2").exists()


def test_register_project_inputs_no_slug_means_no_onboarding_and_write_default_honoured(root, tmp_path, monkeypatch):
    """Without a parsable GitHub remote, onboarding is NOT enabled (an empty allowlist
    would bind an `onboard_project` that can only refuse); the entry still registers.
    `onboarding.write_default` decides the entry's write flag, like the tool does."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _pm_lock(ws)
    repo = tmp_path / "local-only"
    repo.mkdir()
    monkeypatch.setattr(manager, "github_slug_for_checkout", lambda p: "")
    manager._apply_bundle_config_inputs(cfg, lock, {"board.repo": str(repo), "board.coder": "x"})
    assert manager.register_project_inputs(cfg, lock) == [str(repo)]
    doc = yaml.safe_load(cfg.read_text())
    assert doc["projects"] == [{"name": "local-only", "path": str(repo), "write": False}]
    assert "onboarding" not in doc
    # write_default flips the registered entry to read-write.
    ws2 = root / "agent2"
    cfg2 = _seed_config(ws2)
    cfg2.write_text(cfg2.read_text() + "onboarding:\n  write_default: true\n")
    lock2 = _pm_lock(ws2)
    manager._apply_bundle_config_inputs(cfg2, lock2, {"board.repo": str(repo), "board.coder": "x"})
    manager.register_project_inputs(cfg2, lock2)
    doc2 = yaml.safe_load(cfg2.read_text())
    assert doc2["projects"][0]["write"] is True
    assert doc2["onboarding"] == {"write_default": True}  # an existing section is never touched


def test_required_gate_edge_cases(root, tmp_path):
    """A required boolean never gates (the toggle always has a value); a relative
    `project` path is reported with the reason; a pending defaults overlay counts."""
    import json

    ws = root / "agent"
    cfg = _seed_config(ws)
    (ws / "plugins.lock").write_text(
        json.dumps(
            {
                "bundles": [
                    {
                        "id": "b",
                        "config_inputs": [
                            {"key": "board.flag", "label": "Flag", "type": "boolean", "required": True},
                            {"key": "board.repo", "label": "Repo", "type": "path", "required": True, "project": True},
                            {"key": "board.coder", "label": "Coder", "type": "delegate", "required": True},
                        ],
                    }
                ]
            }
        )
    )
    lock = ws / "plugins.lock"
    manager._apply_bundle_config_inputs(cfg, lock, {"board.repo": "./rel", "board.coder": ""})
    missing = manager.missing_required_config_inputs(cfg, lock)
    assert [m["key"] for m in missing] == ["board.repo", "board.coder"]
    assert missing[0]["label"] == "Repo — must be an absolute path"
    # The host path passes the bundle's pending `config:` overlay — a key it fills is present.
    missing = manager.missing_required_config_inputs(cfg, lock, {"board": {"coder": "cc"}})
    assert [m["key"] for m in missing] == ["board.repo"]
    # A relative project path is never registered either.
    assert manager.register_project_inputs(cfg, lock) == []


def test_copy_host_delegates_never_swallows_a_sibling_secret(root, tmp_path):
    """`cc` vs `cc.prod`: only `cc.env.*` / `cc.<secret field>` keys travel."""
    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _pm_lock(ws)
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text(
        "delegates:\n  - name: cc\n    type: acp\n    command: /x\n  - name: cc.prod\n    type: acp\n    command: /y\n"
    )
    (host / "secrets.yaml").write_text(
        "delegate_secrets:\n  cc.env.KEY: sk-cc\n  cc.prod.env.KEY: sk-PROD\n  cc.auth.token: tok\n"
    )
    assert manager.copy_host_delegates(cfg, lock, {"board.coder": "cc"}, str(host)) == ["cc"]
    sec = yaml.safe_load((ws / "secrets.yaml").read_text())
    assert sec["delegate_secrets"] == {"cc.env.KEY": "sk-cc", "cc.auth.token": "tok"}


def test_cli_new_answers_config_inputs_and_copies_the_delegate(root, tmp_path, monkeypatch, capsys):
    """`workspace new --bundle … --input k=v` answers the Configure prompts the console
    would ask; the picked delegate is copied from the HOST config (the CLI runs inside
    the host) without inheriting the host model; a malformed --input is a usage error."""
    from graph import config_io
    from graph.workspaces import cli

    host = _host_dir(tmp_path)
    monkeypatch.setattr(config_io, "config_yaml_path", lambda: host / "langgraph-config.yaml")
    monkeypatch.setattr(manager, "github_slug_for_checkout", lambda p: "")

    def fake_install(ws, bundle, ref=None):
        _pm_lock(ws)
        return ["board"]

    monkeypatch.setattr(manager, "_install_bundle_into", fake_install)
    repo = tmp_path / "dev" / "r"
    repo.mkdir(parents=True)
    assert cli.run_workspace_cli(["new", "cli-pm", "--bundle", "https://x/pm", "--input", "nonsense"]) == 2
    rc = cli.run_workspace_cli(
        [
            "new",
            "cli-pm",
            "--bundle",
            "https://x/pm",
            "--input",
            f"board.repo={repo}",
            "--input",
            "board.coder=claude-code",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "created workspace cli-pm" in out
    ws = next(p for p in root.iterdir() if p.name.startswith("cli-pm"))
    doc = yaml.safe_load((ws / "config" / "langgraph-config.yaml").read_text())
    assert doc["board"] == {"repo": str(repo), "coder": "claude-code", "loop_enabled": False}
    assert [d["name"] for d in doc["delegates"]] == ["claude-code"]
    assert doc["projects"][0]["path"] == str(repo)


def test_copy_host_delegates_treats_a_fleet_shared_pick_as_inherited(root, tmp_path, monkeypatch):
    """A picked delegate that lives in the box's host layer (ADR 0105) is reachable by
    the member live — nothing is copied, nothing is refused."""
    from graph import config_io

    ws = root / "agent"
    cfg = _seed_config(ws)
    lock = _pm_lock(ws)
    host = tmp_path / "host"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text("model:\n  name: m\n")  # no agent-scoped delegates
    monkeypatch.setattr(config_io, "read_host_delegates", lambda: [{"name": "cc", "type": "acp", "command": "/x"}])
    assert manager.copy_host_delegates(cfg, lock, {"board.coder": "cc"}, str(host)) == ["cc"]
    assert "delegates" not in yaml.safe_load(cfg.read_text())  # inherited, not copied
    assert manager._uncopied_required_delegates(lock, {"board.coder": "cc"}, ["cc"]) == []


# ── the shape a new workspace is CREATED in (#3128) ───────────────────────────────────
#
# ADR 0106's removal of `model.provider` / `model.api_base` / `model.api_key` is blocked
# on no shipped path still PRODUCING configs without a `providers:` registry. Loading one
# is not evidence: `LangGraphConfig.from_dict` migrates in memory and never rewrites the
# file, so these assert the persisted YAML.


def test_a_new_workspace_is_created_with_an_explicit_provider_registry(root):
    rec = manager.create("fresh")
    cfg = yaml.safe_load((root / rec["id"] / "config" / "langgraph-config.yaml").read_text())

    assert cfg["providers"] == [{"id": "gateway", "type": "openai-compat"}]
    # The three retired fields are what the registry replaces; a template that emits them
    # is why the deprecation cannot complete.
    assert cfg["model"] == {"name": "protolabs/reasoning"}


def test_a_new_workspace_on_a_hosted_box_inherits_the_box_gateway(root, tmp_path, monkeypatch):
    """The template's registry entry must DEFER to the box's, not replace it.

    `_merge_provider_lists` overlays an agent entry on the host entry with the same id
    field by field, so an agent-side `base_url: ""` wins over the box's real endpoint.
    A template that spelled its blanks out would have handed every workspace created on
    a hosted box a gateway with nowhere to send requests — while looking, in the file,
    like a perfectly ordinary empty placeholder.
    """
    from graph.config import LangGraphConfig

    host_cfg = tmp_path / "host-config.yaml"
    host_cfg.write_text(
        "providers:\n"
        "  - id: gateway\n    type: openai-compat\n    label: protoLabs.studio\n"
        "    base_url: https://api.proto-labs.ai/v1\n"
        "model:\n  api_base: https://api.proto-labs.ai/v1\n"
    )
    monkeypatch.setenv("PROTOAGENT_HOST_CONFIG", str(host_cfg))

    rec = manager.create("hosted")
    loaded = LangGraphConfig.from_yaml(str(root / rec["id"] / "config" / "langgraph-config.yaml"))

    gateway = [p for p in loaded.providers if p.id == "gateway"]
    assert [(p.base_url, p.label) for p in gateway] == [("https://api.proto-labs.ai/v1", "protoLabs.studio")]
    # The legacy field too: the old template's `api_base: ""` shadowed this one, which
    # the registry happened to mask on the routes that consult it.
    assert loaded.api_base == "https://api.proto-labs.ai/v1"


def test_inheriting_from_a_legacy_agent_does_not_strand_its_gateway(root, tmp_path):
    """A pre-ADR-0106 source keeps its connection in `model.api_base`, and the runtime
    rebuilds a registry from that — but only when `providers:` is ABSENT.

    Now that the template ships a blank `gateway` entry, leaving it behind would answer
    "does this config already have a registry?" with yes, using a connection that has no
    endpoint. The inherited gateway would resolve to nothing, with nothing to read that
    says so.
    """
    from graph.config import LangGraphConfig

    host = tmp_path / "legacy"
    host.mkdir()
    (host / "langgraph-config.yaml").write_text(
        "identity:\n  name: Legacy\n"
        "model:\n  provider: openai\n  name: protolabs/smart\n"
        "  api_base: https://legacy.example/v1\n  api_key: sk-legacy-inline\n"
    )

    rec = manager.create("heir", inherit_model=str(host))
    cfg_path = root / rec["id"] / "config" / "langgraph-config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())

    assert "providers" not in cfg, "the blank template registry must not outlive a legacy inherit"
    assert cfg["model"]["api_base"] == "https://legacy.example/v1"

    # The property that actually matters: the endpoint survives to a resolved connection.
    loaded = LangGraphConfig.from_dict(cfg)
    assert [p.base_url for p in loaded.providers if p.id == "gateway"] == ["https://legacy.example/v1"]


# ── Langfuse tracing travels with the model connection (new agents are traced) ────────


def _tracing_host(tmp_path, *, enabled: bool, inline_keys: bool = False):
    host = tmp_path / "host"
    host.mkdir()
    keys = "  public_key: pk-lf-inline\n  secret_key: sk-lf-inline\n" if inline_keys else ""
    (host / "langgraph-config.yaml").write_text(
        "model:\n  name: m\n  provider: openai\n"
        f"tracing:\n  enabled: {str(enabled).lower()}\n  host: https://langfuse.example\n{keys}"
    )
    if not inline_keys:
        (host / "secrets.yaml").write_text("tracing:\n  public_key: pk-lf-host\n  secret_key: sk-lf-host\n")
    return host


def test_a_new_agent_inherits_the_hosts_tracing(root, tmp_path, monkeypatch):
    """Before this, every new or rebuilt agent booted 'Langfuse not configured'."""
    # resolve_credentials prefers LANGFUSE_* from the environment by design; a developer
    # shell or CI runner exporting them would otherwise decide this test's answer.
    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST", "LANGFUSE_URL"):
        monkeypatch.delenv(var, raising=False)
    from graph.config import LangGraphConfig
    from observability.tracing import resolve_credentials

    rec = manager.create("kid", inherit_model=str(_tracing_host(tmp_path, enabled=True)))
    cfg = root / rec["id"] / "config"

    doc = yaml.safe_load((cfg / "langgraph-config.yaml").read_text())
    assert doc["tracing"] == {"enabled": True, "host": "https://langfuse.example"}
    assert yaml.safe_load((cfg / "secrets.yaml").read_text())["tracing"] == {
        "public_key": "pk-lf-host",
        "secret_key": "sk-lf-host",
    }
    # What matters: the new agent's own config resolves a usable Langfuse destination.
    loaded = LangGraphConfig.from_yaml(str(cfg / "langgraph-config.yaml"))
    assert resolve_credentials(loaded)[1:] == ("sk-lf-host", "https://langfuse.example", "config")


def test_disabled_tracing_does_not_travel(root, tmp_path):
    rec = manager.create("kid", inherit_model=str(_tracing_host(tmp_path, enabled=False)))
    cfg = root / rec["id"] / "config"

    assert "tracing" not in (yaml.safe_load((cfg / "langgraph-config.yaml").read_text()) or {})
    secrets_file = cfg / "secrets.yaml"
    assert not secrets_file.exists() or "tracing" not in (yaml.safe_load(secrets_file.read_text()) or {})


def test_inline_host_tracing_keys_land_in_the_members_secrets_not_its_yaml(root, tmp_path):
    rec = manager.create("kid", inherit_model=str(_tracing_host(tmp_path, enabled=True, inline_keys=True)))
    cfg = root / rec["id"] / "config"

    assert "public_key" not in yaml.safe_load((cfg / "langgraph-config.yaml").read_text())["tracing"]
    assert yaml.safe_load((cfg / "secrets.yaml").read_text())["tracing"] == {
        "public_key": "pk-lf-inline",
        "secret_key": "sk-lf-inline",
    }


def test_a_whitespace_only_secret_never_overrides_a_real_inline_tracing_key(root, tmp_path):
    host = _tracing_host(tmp_path, enabled=True, inline_keys=True)
    (host / "secrets.yaml").write_text("tracing:\n  public_key: '   '\n  secret_key: ''\n")

    rec = manager.create("kid", inherit_model=str(host))
    secrets = yaml.safe_load((root / rec["id"] / "config" / "secrets.yaml").read_text())

    assert secrets["tracing"] == {"public_key": "pk-lf-inline", "secret_key": "sk-lf-inline"}


# ── bundle install failures say WHY (the analyst-archetype 400, 2026-10-03) ───────────────────

# What the frozen desktop's `plugin install` child actually wrote: httpx narration first, the
# CLI's `✗ <reason>` last. The old `stderr[:400]` kept the narration and cut off the reason.
_ANALYST_STDERR = (
    '2026-10-03 17:26:43,676 INFO httpx HTTP Request: GET https://api.github.com/repos/protoLabsAI/analyst-archetype/commits/HEAD "HTTP/1.1 200 OK"\n'
    '2026-10-03 17:26:43,852 INFO httpx HTTP Request: GET https://codeload.github.com/protoLabsAI/analyst-archetype/tar.gz/c5ea817536d5bfaa71d7d295a9e3aebe11202a68 "HTTP/1.1 200 OK"\n'
    '2026-10-03 17:26:44,424 INFO httpx HTTP Request: GET https://api.github.com/repos/protoLabsAI/data-plugin/commits/v0.1.0 "HTTP/1.1 200 OK"\n'
    '2026-10-03 17:26:44,613 INFO httpx HTTP Request: GET https://codeload.github.com/protoLabsAI/data-plugin/tar.gz/f56c068ec19760f4eac36e1ab94026b55c8323b2 "HTTP/1.1 200 OK"\n'
    "✗ 'data' needs duckdb as a HOST-scoped dep, which a frozen app cannot satisfy: the plugin imports it in "
    "this process, and the managed Python runtime (which is where deps get installed) only serves execute_code "
    "children — separate site-packages. Vendor the code, drop the dependency, or ship it in the app bundle. "
    "(Declare scope: runtime if it is only imported by execute_code.)\n"
)


def test_bundle_install_failure_surfaces_the_cli_reason_not_httpx_noise(monkeypatch, tmp_path, caplog):
    import logging
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, stdout="", stderr=_ANALYST_STDERR)
    )
    with caplog.at_level(logging.WARNING, logger="protoagent.workspaces"):
        with pytest.raises(manager.WorkspaceError) as exc:
            manager._install_bundle_into(tmp_path, "https://github.com/protoLabsAI/analyst-archetype")
    msg = str(exc.value)
    assert msg.startswith("bundle install failed: 'data' needs duckdb as a HOST-scoped dep")
    assert msg.endswith("(Declare scope: runtime if it is only imported by execute_code.)")  # not truncated
    assert "httpx" not in msg and "HTTP Request" not in msg
    # The hub log gets the reason AND the full child output.
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "needs duckdb as a HOST-scoped dep" in logged and "codeload.github.com" in logged


@pytest.mark.parametrize(
    "stdout, stderr, want",
    [
        ("", _ANALYST_STDERR, "'data' needs duckdb"),
        # A crash: no ✗ line — the traceback's last line, never an INFO line after it.
        (
            "",
            '2026-10-03 1:2:3,4 INFO httpx GET x\nTraceback (most recent call last):\n  File "x"\nValueError: bad manifest\n',
            "ValueError: bad manifest",
        ),
        # Only narration + an ERROR log line → the ERROR line.
        (
            "",
            "2026-10-03 17:00:00,000 INFO httpx GET a\n2026-10-03 17:00:00,001 ERROR protoagent boom happened\n",
            "ERROR protoagent boom happened",
        ),
        # The ✗ line on stdout (some CLI paths print there) still wins over stderr noise.
        (
            "✗ plugin 'x' already installed — from 'y'; use --force to replace.\n",
            "2026-10-03 17:00:00,000 INFO httpx GET a\n",
            "plugin 'x' already installed",
        ),
        # A multi-line ✗ (git's own error follows on the next lines) keeps its continuation.
        (
            "",
            "2026-10-03 17:00:00,000 INFO httpx GET a\n✗ git clone https://github.com/o/nope failed: Cloning into '/tmp/r'...\nremote: Repository not found.\nfatal: repository 'https://github.com/o/nope/' not found\n",
            "Cloning into '/tmp/r'... remote: Repository not found. fatal: repository",
        ),
        # A crash with boot banners on stdout: stderr's last line, not the banner.
        (
            "[metrics] Prometheus metrics initialized\n[trace_export] fleet trace export disabled.\n",
            "Traceback (most recent call last):\nOSError: disk full\n",
            "OSError: disk full",
        ),
        # Nothing at all → the exit code, never an empty detail.
        ("", "", "exited 2"),
    ],
)
def test_install_failure_reason(stdout, stderr, want):
    got = manager.install_failure_reason(stdout, stderr, 2)
    assert want in got
    assert "INFO httpx" not in got


def test_install_failure_reason_caps_a_runaway_line():
    got = manager.install_failure_reason("", "✗ " + "x" * 5000, 1)
    assert len(got) <= 1500 and got.endswith("…")


def test_bundle_install_timeout_is_a_workspace_error(monkeypatch, tmp_path):
    import subprocess

    def _run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"), stderr="2026-10-03 17:00:00,000 INFO httpx GET a\n")

    monkeypatch.setattr(subprocess, "run", _run)
    with pytest.raises(manager.WorkspaceError, match="timed out after 300s"):
        manager._install_bundle_into(tmp_path, "https://github.com/acme/stack")


def test_plugin_cli_keeps_httpx_quiet(monkeypatch):
    """The child `plugin install` must not narrate HTTP requests onto the stderr its caller parses."""
    import logging

    from graph.plugins import cli

    for name in ("httpx", "httpcore"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.INFO)

    def _stop():
        raise SystemExit(0)

    monkeypatch.setattr(cli, "_build_parser", _stop)
    with pytest.raises(SystemExit):
        cli.run_plugin_cli(["list"])
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_create_pins_bundle_ref_into_install_and_record(root, tmp_path, monkeypatch):
    """A bundle created at a ref ("From a bundle URL") installs AT that ref and records it."""
    host = _host_dir(tmp_path)
    seen: dict = {}

    def fake_install(ws, bundle, ref=None):
        seen.update(bundle=bundle, ref=ref)
        return []

    monkeypatch.setattr(manager, "_install_bundle_into", fake_install)
    rec = manager.create("pinned", bundle="https://example/b", bundle_ref="v0.1.0", inherit_model=str(host))
    assert seen == {"bundle": "https://example/b", "ref": "v0.1.0"}
    ws_doc = yaml.safe_load((root / rec["id"] / "workspace.yaml").read_text())
    assert ws_doc["bundle_ref"] == "v0.1.0"


def test_install_bundle_into_passes_ref_to_the_cli(monkeypatch, tmp_path):
    import subprocess

    seen: list[list[str]] = []

    def _run(argv, **kw):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(manager.subprocess, "run", _run)
    manager._install_bundle_into(tmp_path, "https://github.com/acme/stack", ref="v2")
    manager._install_bundle_into(tmp_path, "https://github.com/acme/stack")
    assert seen[0][seen[0].index("--ref") + 1] == "v2"
    assert "--ref" not in seen[1]
