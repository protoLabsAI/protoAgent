"""plugin-devkit — the featured full-bundle reference + scaffolder (ADR 0027, ADR 0096)."""

from __future__ import annotations

import asyncio
import importlib.util
import shutil
from pathlib import Path

from graph.config import LangGraphConfig
from graph.plugins import loader as plugin_loader
from graph.plugins.loader import load_plugins
import pytest

REPO = Path(__file__).resolve().parent.parent


def _cfg(**kw):
    return LangGraphConfig(**kw)


def _load_devkit_module(tmp_path):
    spec = importlib.util.spec_from_file_location("pdk_test", str(REPO / "plugins" / "plugin-devkit" / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(coro):
    return asyncio.run(coro)


def test_devkit_loads_as_a_full_bundle(monkeypatch, tmp_path):
    root = tmp_path / "plugins"
    shutil.copytree(REPO / "plugins" / "plugin-devkit", root / "plugin-devkit")
    monkeypatch.setattr(plugin_loader, "_plugin_roots", lambda config: [root])
    res = load_plugins(_cfg(plugins_enabled=["plugin-devkit"]))
    meta = next(m for m in res.meta if m["id"] == "plugin-devkit")
    assert meta["loaded"], meta.get("error")
    for name in ("scaffold_plugin", "plugin_list_files", "plugin_read_file", "plugin_write_file", "test_plugin"):
        assert name in meta["tools"]
    # The conventional skills/ dir counts in the meta (it always LOADED; the count
    # said 0, which read as "no skill shipped" in the boot log and runtime status).
    assert meta["skills"] >= 1
    assert any(s.name == "plugin-architect" for s in res.subagents)
    assert any(p.name == "skills" and "plugin-devkit" in str(p) for p in res.skill_dirs)
    assert any(p.name == "workflows" and "plugin-devkit" in str(p) for p in res.workflow_dirs)
    assert meta["routers"] >= 1  # the /guide view


def test_scaffold_produces_a_loadable_plugin(monkeypatch, tmp_path):
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    msg = _run(
        scaffold.ainvoke(
            {
                "name": "My Cool Plugin",
                "summary": "demo",
                "with_view": True,
                "with_skill": True,
                "with_workflow": True,
                "enable": False,
            }
        )
    )
    assert "scaffolded" in msg
    pdir = out_root / "my-cool-plugin"
    assert (pdir / "protoagent.plugin.yaml").exists()
    assert (pdir / "__init__.py").exists()
    assert (pdir / "skills").is_dir() and (pdir / "workflows").is_dir()

    # the scaffolded skeleton must itself LOAD (enable it + run the loader)
    monkeypatch.setattr(plugin_loader, "_plugin_roots", lambda config: [out_root])
    res = load_plugins(_cfg(plugins_enabled=["my-cool-plugin"]))
    meta = next(m for m in res.meta if m["id"] == "my-cool-plugin")
    assert meta["loaded"], meta.get("error")
    assert "my_cool_plugin_hello" in meta["tools"]


def test_scaffold_refuses_overwrite(tmp_path):
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "dup", "enable": False}))
    assert "already exists" in _run(scaffold.ainvoke({"name": "dup", "enable": False}))


def test_scaffold_communication_plugin(monkeypatch, tmp_path):
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    msg = _run(scaffold.ainvoke({"name": "My Chat", "summary": "demo", "with_comms": True}))
    assert "communication plugin" in msg
    pdir = out_root / "my-chat"
    manifest = (pdir / "protoagent.plugin.yaml").read_text()
    init = (pdir / "__init__.py").read_text()
    assert "config_section: my-chat" in manifest and "bot_token" in manifest
    assert "register_chat_surface" in init and "class MyChatAdapter" in init

    # the scaffolded comms skeleton must itself LOAD (registers a surface)
    monkeypatch.setattr(plugin_loader, "_plugin_roots", lambda config: [out_root])
    res = load_plugins(_cfg(plugins_enabled=["my-chat"]))
    meta = next(m for m in res.meta if m["id"] == "my-chat")
    assert meta["loaded"], meta.get("error")


def test_scaffold_enable_hot_reloads_when_live(monkeypatch, tmp_path):
    """enable=True (the default) drives the live hot-reload path so a freshly
    scaffolded plugin loads without a restart — it adds the new id to
    plugins.enabled (preserving the rest) and reloads via _apply_settings_changes."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()

    import server.agent_init as agent_init
    from runtime.state import STATE

    class _Cfg:
        plugins_enabled = ["existing"]
        plugins_disabled = []

    captured: dict = {}

    def _fake_apply(config=None, soul=None, layer="agent"):
        captured["config"] = config
        return (True, [])

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "graph_config", _Cfg(), raising=False)
    monkeypatch.setattr(agent_init, "_apply_settings_changes", _fake_apply)
    # _live_enable now confirms the plugin actually LOADED (not just that the config
    # reload ran) — the loader publishes that on STATE.plugin_meta.
    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [{"id": "live-one", "enabled": True, "loaded": True, "tools": ["live_one_hello"]}],
        raising=False,
    )

    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    msg = _run(scaffold.ainvoke({"name": "Live One"}))  # enable defaults True
    assert "enabled + loaded live" in msg and "live_one_hello" in msg
    assert captured["config"]["plugins"]["enabled"] == ["existing", "live-one"]


def test_enable_plugin_tool_noop_without_graph(monkeypatch):
    """enable_plugin / reload_plugins degrade gracefully when there's no live agent."""
    mod = _load_devkit_module(None)
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", None, raising=False)
    assert "not running" in _run(mod.enable_plugin.ainvoke({"plugin_id": "whatever"}))
    assert "no live agent" in _run(mod.reload_plugins.ainvoke({}))


def test_live_enable_reports_a_plugin_that_failed_to_load(monkeypatch):
    """The make-test-live reliability fix: a plugin whose register() raises is *skipped*
    (best-effort load), so the config reload 'succeeds' — but the agent must be told it
    FAILED to load (with the error AND the traceback, ADR 0096 D4) rather than 'live',
    so it fixes-and-reloads instead of testing a no-op."""
    mod = _load_devkit_module(None)
    import server.agent_init as agent_init
    from runtime.state import STATE

    class _Cfg:
        plugins_enabled: list = []
        plugins_disabled: list = []

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "graph_config", _Cfg(), raising=False)
    monkeypatch.setattr(agent_init, "_apply_settings_changes", lambda **k: (True, []))
    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [
            {
                "id": "broken",
                "enabled": True,
                "loaded": False,
                "error": "boom: bad import",
                "traceback": "Traceback (most recent call last):\n  …\nValueError: boom",
            }
        ],
        raising=False,
    )
    out = _run(mod.enable_plugin.ainvoke({"plugin_id": "broken"}))
    assert "FAILED to load" in out and "boom" in out
    assert "ValueError" in out  # the traceback rides along (D4)
    # reload_plugins surfaces the same failure (so the iterate loop is honest)
    assert "FAILED to load" in _run(mod.reload_plugins.ainvoke({}))


def test_reload_ignores_disabled_plugins(monkeypatch):
    """A DISABLED plugin never loads by design — reload_plugins must not report it as a
    failure (previously ~a dozen 'unknown error' lines buried any real breakage)."""
    mod = _load_devkit_module(None)
    import server.agent_init as agent_init
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(agent_init, "_apply_settings_changes", lambda **k: (True, []))
    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [
            {"id": "off-one", "enabled": False, "loaded": False},
            {"id": "off-two", "enabled": False, "loaded": False},
            {"id": "really-broken", "enabled": True, "loaded": False, "error": "kapow"},
        ],
        raising=False,
    )
    out = _run(mod.reload_plugins.ainvoke({}))
    assert "really-broken" in out and "kapow" in out
    assert "off-one" not in out and "off-two" not in out


def test_reload_tools_are_async(tmp_path):
    """ADR 0096 D9: the tools that trigger the heavy graph recompile must be async
    (offloading via asyncio.to_thread) — a sync body only stays off the event loop by
    accident of LangChain's executor plumbing."""
    mod = _load_devkit_module(tmp_path)
    assert mod.enable_plugin.coroutine is not None
    assert mod.reload_plugins.coroutine is not None
    assert mod._build_scaffold_tool(None).coroutine is not None
    assert mod._build_test_tool(None).coroutine is not None


def test_file_tools_roundtrip_and_fence(tmp_path):
    """plugin_list_files / plugin_read_file / plugin_write_file — the edit half of the
    loop (ADR 0096 D2), fenced to the plugins dir."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    (tmp_path / "outside.txt").write_text("secret")
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Edit Me", "enable": False}))

    tools = {t.name: t for t in mod._build_file_tools({"target_dir": str(out_root)})}
    listing = tools["plugin_list_files"].invoke({"plugin_id": "edit-me"})
    assert "__init__.py" in listing and "protoagent.plugin.yaml" in listing

    body = tools["plugin_read_file"].invoke({"plugin_id": "edit-me", "path": "__init__.py"})
    assert "def register" in body

    out = tools["plugin_write_file"].invoke({"plugin_id": "edit-me", "path": "notes.md", "content": "hello"})
    assert out.startswith("✓") and (out_root / "edit-me" / "notes.md").read_text() == "hello"

    # the fence: relative-only, no .., no absolute, ids are slugs, unknown ids refused
    assert "✗" in tools["plugin_read_file"].invoke({"plugin_id": "edit-me", "path": "../outside.txt"})
    assert "✗" in tools["plugin_write_file"].invoke({"plugin_id": "edit-me", "path": "/tmp/x", "content": "x"})
    assert "✗" in tools["plugin_read_file"].invoke({"plugin_id": "../edit-me", "path": "__init__.py"})
    assert "✗" in tools["plugin_list_files"].invoke({"plugin_id": "no-such-plugin"})


@pytest.mark.parametrize("folder", ["agent_browser", "agent-browser"])
def test_file_tools_explain_bundled_plugins_without_granting_access(monkeypatch, tmp_path, folder):
    from graph.plugins import installer

    mod = _load_devkit_module(tmp_path)
    bundled = tmp_path / "bundled"
    pdir = bundled / folder
    pdir.mkdir(parents=True)
    (pdir / "protoagent.plugin.yaml").write_text("id: agent_browser\nname: Agent Browser\nversion: 1.0.0\n")
    source = pdir / "__init__.py"
    source.write_text("# bundled source\n")
    monkeypatch.setattr(installer, "bundled_plugins_dir", lambda: bundled)
    monkeypatch.setattr(mod.scaffold, "live_plugins_dir", lambda: tmp_path / "live")

    with pytest.raises(ValueError, match="bundled with protoAgent"):
        mod._plugin_dir("agent_browser", None)
    tools = {t.name: t for t in mod._build_file_tools(None)}
    for name, args in (
        ("plugin_list_files", {}),
        ("plugin_read_file", {"path": "__init__.py"}),
        ("plugin_write_file", {"path": "__init__.py", "content": "overwritten"}),
        ("plugin_write_file", {"path": "new.txt", "content": "created"}),
    ):
        msg = tools[name].invoke({"plugin_id": "agent_browser", **args})
        assert msg.startswith("✗")
        assert "bundled with protoAgent" in msg and str(pdir) in msg
        assert "not in the plugins dir" in msg
        assert "only reach plugins scaffolded or installed into the plugins dir" in msg
        assert "core file tools" in msg and "protoAgent PR" in msg
        assert "scaffold_plugin" not in msg and "check the id" not in msg
    assert source.read_text() == "# bundled source\n"
    assert not (pdir / "new.txt").exists()

    # An installed copy still takes precedence over the bundled diagnostic.
    live = tmp_path / "live" / "agent_browser"
    live.mkdir(parents=True)
    (live / "protoagent.plugin.yaml").write_text("id: agent_browser\n")
    assert mod._plugin_dir("agent_browser", None) == live.resolve()
    assert tools["plugin_write_file"].invoke(
        {"plugin_id": "agent_browser", "path": "notes.txt", "content": "installed"}
    ).startswith("✓")
    assert tools["plugin_read_file"].invoke(
        {"plugin_id": "agent_browser", "path": "notes.txt"}
    ) == "installed"
    assert "notes.txt" in tools["plugin_list_files"].invoke({"plugin_id": "agent_browser"})


@pytest.mark.parametrize("broken_lookup", [False, True])
def test_file_tools_keep_not_found_message_when_bundled_lookup_misses(monkeypatch, tmp_path, broken_lookup):
    from graph.plugins import installer

    mod = _load_devkit_module(tmp_path)

    def bundled_dir():
        if broken_lookup:
            raise RuntimeError("broken instance path")
        return tmp_path / "bundled"

    monkeypatch.setattr(installer, "bundled_plugins_dir", bundled_dir)
    monkeypatch.setattr(mod.scaffold, "live_plugins_dir", lambda: tmp_path / "live")
    expected = "no plugin 'missing' in the plugins dir — scaffold_plugin creates one, or check the id"
    with pytest.raises(ValueError) as exc:
        mod._plugin_dir("missing", None)
    assert str(exc.value) == expected
    tools = {t.name: t for t in mod._build_file_tools(None)}
    assert tools["plugin_list_files"].invoke({"plugin_id": "missing"}) == f"✗ {expected}"


def test_plugin_read_file_paginates_by_line(tmp_path):
    """plugin_read_file offset/limit (#2840) — line-addressed pagination matching
    core read_file (#2709): defaults return a small file whole, an explicit window
    returns exactly those lines with a continuation hint naming the next offset."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Pager", "enable": False}))

    tools = {t.name: t for t in mod._build_file_tools({"target_dir": str(out_root)})}
    body = "".join(f"line {n}\n" for n in range(1, 11))  # 10 numbered lines
    tools["plugin_write_file"].invoke({"plugin_id": "pager", "path": "notes.md", "content": body})

    # defaults: the whole small file in one call, verbatim (backward compatible)
    assert tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "notes.md"}) == body

    # an explicit window returns exactly those lines + the next offset to continue
    page = tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "notes.md", "offset": 3, "limit": 4})
    assert page.startswith("line 3\nline 4\nline 5\nline 6\n")
    assert "line 2" not in page and "line 7\n" not in page
    assert "showing lines 3-6 of 10" in page and "offset=7" in page

    # limit alone pages from the top and still names the continuation
    page = tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "notes.md", "limit": 2})
    assert page.startswith("line 1\nline 2\n") and "offset=3" in page

    # a window ending exactly at EOF reports the range but no further offset
    tail = tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "notes.md", "offset": 9})
    assert tail.startswith("line 9\nline 10\n")
    assert "showing lines 9-10 of 10" in tail and "offset=" not in tail

    # past-EOF offsets refuse instead of returning an empty success
    assert "✗ offset 42" in tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "notes.md", "offset": 42})

    # a file bigger than the read cap paginates instead of char-truncating: the
    # first default call cuts at a line boundary and names the offset that reads
    # the remainder in full
    long_line = "x" * 1000
    big = "".join(f"{long_line} {n}\n" for n in range(1, 61))  # ~60KB, 60 lines
    tools["plugin_write_file"].invoke({"plugin_id": "pager", "path": "big.md", "content": big})
    first = tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "big.md"})
    assert "… ✂ (showing lines 1-" in first and "of 60" in first
    next_offset = int(first.rsplit("offset=", 1)[1].split(" ", 1)[0])
    rest = tools["plugin_read_file"].invoke({"plugin_id": "pager", "path": "big.md", "offset": next_offset})
    assert rest.endswith(f"showing lines {next_offset}-60 of 60)")


def test_status_payload_lists_only_devkit_root_plugins(monkeypatch, tmp_path):
    """The /status view's data (ADR 0096 D8): plugins under the devkit's roots with
    load state + contributions; bundled plugins (not under the roots) never appear."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Seen One", "enable": False}))

    from runtime.state import STATE

    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [
            {
                "id": "seen-one",
                "enabled": True,
                "loaded": True,
                "version": "0.1.0",
                "tools": ["seen_one_hello"],
                "skills": 0,
            },
            {"id": "artifact", "enabled": True, "loaded": True, "tools": ["show_artifact"], "skills": 1},
        ],
        raising=False,
    )
    payload = mod._status_payload(str(out_root))
    assert [p["id"] for p in payload["plugins"]] == ["seen-one"]
    row = payload["plugins"][0]
    assert row["loaded"] and "seen_one_hello" in row["tools"] and row["summary"]
    assert str(out_root) in payload["roots"][0]


def test_status_routes_exist(tmp_path):
    """Page (public) + data (gated) — the two-router pattern for the status view."""
    mod = _load_devkit_module(tmp_path)
    router = mod._build_guide_router()
    page_paths = [r.path for r in router.routes]
    assert "/status" in page_paths and "/guide" in page_paths
    data_paths = [r.path for r in mod._build_status_api_router(None).routes]
    assert "/status" in data_paths
    # The live-QA bug: the relay only forwards to SUBSCRIBERS — the page must send
    # protoagent:subscribe, or listening for protoagent:event silently gets nothing.
    status_route = next(r for r in router.routes if r.path == "/status")
    import inspect

    src = inspect.getsource(status_route.endpoint)
    assert "protoagent:subscribe" in src and "plugin.#" in src


def test_status_payload_excludes_installed_plugins(monkeypatch, tmp_path):
    """Live QA: the git-installed google plugin (18 tool chips) drowned the page.
    plugins.lock-tracked ids are INSTALLS, not agent builds — excluded."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Mine", "enable": False}))
    _run(scaffold.ainvoke({"name": "Installed Thing", "enable": False}))  # same dir, but lock-tracked

    import graph.plugins.loader as loader_mod
    from runtime.state import STATE

    monkeypatch.setattr(loader_mod, "_tracked_ids", lambda: {"installed-thing"})
    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [
            {"id": "mine", "enabled": True, "loaded": True, "tools": ["mine_hello"], "skills": 0},
            {"id": "installed-thing", "enabled": True, "loaded": True, "tools": ["x"], "skills": 0},
        ],
        raising=False,
    )
    payload = mod._status_payload(str(out_root))
    assert [p["id"] for p in payload["plugins"]] == ["mine"]


def test_test_plugin_runs_in_a_sandbox_copy(tmp_path):
    """A suite may create/delete anything in its cwd — so the cwd must not be the
    real plugin dir. Live QA (2026-08-07): a coder-authored empty-state test deleted
    the plugin's live data file mid-demo."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Destructo", "with_tests": True, "enable": False}))
    pdir = out_root / "destructo"
    (pdir / "data.jsonl").write_text("precious\n")
    (pdir / "tests" / "test_destructive.py").write_text(
        "import pathlib\n\n"
        "def test_nuke():\n"
        "    p = pathlib.Path(__file__).resolve().parent.parent / 'data.jsonl'\n"
        "    p.unlink()\n"
        "    assert not p.exists()\n"
    )
    tp = mod._build_test_tool({"target_dir": str(out_root)})
    out = _run(tp.ainvoke({"plugin_id": "destructo"}))
    assert out.startswith("✓"), out
    assert (pdir / "data.jsonl").read_text() == "precious\n"  # live dir untouched


def test_test_plugin_reports_no_tests(tmp_path):
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Bare One", "enable": False, "with_tests": False}))
    tp = mod._build_test_tool({"target_dir": str(out_root)})
    out = _run(tp.ainvoke({"plugin_id": "bare-one"}))
    assert "no tests collected" in out


def test_loader_records_traceback(monkeypatch, tmp_path):
    """A register() that raises leaves a bounded traceback on the meta entry (ADR 0096
    D4) — str(exc) alone gives a NameError with no location."""
    root = tmp_path / "plugins"
    (root / "boomer").mkdir(parents=True)
    (root / "boomer" / "protoagent.plugin.yaml").write_text("id: boomer\nname: Boomer\nversion: 0.0.1\nenabled: true\n")
    (root / "boomer" / "__init__.py").write_text("def register(registry):\n    raise ValueError('kapow')\n")
    monkeypatch.setattr(plugin_loader, "_plugin_roots", lambda config: [root])
    res = load_plugins(_cfg(plugins_enabled=["boomer"]))
    meta = next(m for m in res.meta if m["id"] == "boomer")
    assert not meta["loaded"] and "kapow" in meta["error"]
    tb = meta.get("traceback", "")
    assert "ValueError" in tb and "kapow" in tb and len(tb) <= 2000


@pytest.mark.platform_sensitive
def test_scaffold_git_init_makes_a_repo_from_birth(tmp_path):
    """git_init=True (ADR 0096 D6): the scaffold is a git repo with an initial commit."""
    import subprocess

    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    msg = _run(scaffold.ainvoke({"name": "Repo Born", "git_init": True, "enable": False}))
    assert ".git (initial commit)" in msg
    pdir = out_root / "repo-born"
    assert (pdir / ".git").is_dir()
    log = subprocess.run(["git", "log", "--oneline"], cwd=pdir, capture_output=True, text=True, check=True).stdout
    assert "scaffold: initial skeleton" in log


def _acp_raw(name, tmp_path, **extra):
    return {"name": name, "type": "acp", "command": "true", "workdir": str(tmp_path), **extra}


def test_resolve_coder_degrades_honestly(monkeypatch, tmp_path):
    """develop_plugin's delegate resolution (ADR 0096 D5): no roster / wrong name /
    wrong type each name the fix instead of guessing; an explicit pick still wins."""
    import plugins.delegates as delegates_mod

    mod = _load_devkit_module(tmp_path)

    monkeypatch.setattr(delegates_mod, "_load_delegates_config", lambda: [])
    d, err = mod._resolve_coder(None)
    assert d is None and "no `acp` coding delegate configured" in err

    monkeypatch.setattr(delegates_mod, "_load_delegates_config", lambda: [_acp_raw("proto", tmp_path)])
    d, err = mod._resolve_coder(None)
    assert err is None and d.name == "proto"

    d, err = mod._resolve_coder({"coder": "nope"})
    assert d is None and "no delegate named 'nope'" in err

    monkeypatch.setattr(
        delegates_mod,
        "_load_delegates_config",
        lambda: [_acp_raw("proto", tmp_path), _acp_raw("opus", tmp_path)],
    )
    d, err = mod._resolve_coder({"coder": "opus"})
    assert err is None and d.name == "opus"


def test_resolve_coder_multi_default_picks_instead_of_refusing(monkeypatch, tmp_path, caplog):
    """Several acp delegates + no plugin_devkit.coder must default-pick (a
    `sonnet`/`claude-code`-named delegate, else first alphabetically) and log the
    choice — the old refusal text reached the MODEL, which fell back to hand-writing
    the plugin inline, defeating the heavy-build lane."""
    import logging

    import plugins.delegates as delegates_mod

    mod = _load_devkit_module(tmp_path)

    # No conventional name → first alphabetically ("opus" < "proto").
    monkeypatch.setattr(
        delegates_mod,
        "_load_delegates_config",
        lambda: [_acp_raw("proto", tmp_path), _acp_raw("opus", tmp_path)],
    )
    with caplog.at_level(logging.INFO, logger="protoagent.plugins.plugin_devkit"):
        d, err = mod._resolve_coder(None)
    assert err is None and d.name == "opus"
    assert any("defaulting to 'opus'" in r.message for r in caplog.records)

    # A conventionally named coder beats alphabetical order.
    monkeypatch.setattr(
        delegates_mod,
        "_load_delegates_config",
        lambda: [_acp_raw("aardvark", tmp_path), _acp_raw("zeta-sonnet", tmp_path)],
    )
    d, err = mod._resolve_coder(None)
    assert err is None and d.name == "zeta-sonnet"

    # The explicit config pick still overrides the heuristic.
    d, err = mod._resolve_coder({"coder": "aardvark"})
    assert err is None and d.name == "aardvark"


class _FakeAcpAdapter:
    """Stands in for AcpAdapter in ADAPTERS — but the DelegateRegistry parses raw
    entries through the adapter too, so delegate parsing stays the real thing."""

    type = "acp"

    def __init__(self):
        from plugins.delegates.adapters import AcpAdapter

        self._real = AcpAdapter()
        self.calls: dict = {}

    def parse(self, raw):
        return self._real.parse(raw)

    async def forget_session(self, d):
        self.calls["forgot"] = True

    async def dispatch(self, d, prompt, timeout=None):
        self.calls["delegate"] = d
        self.calls["prompt"] = prompt
        return "done: implemented the feature"

    async def teardown(self, d):
        self.calls["torn"] = True


def _stub_pytest_run(monkeypatch, mod) -> list:
    """develop_plugin's spine re-join calls ``_verify_plugin`` → ``_run_pytest``, a real
    nested pytest subprocess. The develop tests assert only that the spine re-joined at
    *test* (the subprocess runner itself is covered by the test_plugin tests above), so
    stub the runner and record the dir it was asked to verify. Skill lint stays real."""
    seen: list = []
    monkeypatch.setattr(mod, "_run_pytest", lambda pdir: seen.append(pdir) or "✓ tests passed (stubbed runner)")
    return seen


def test_develop_plugin_dispatches_scoped_and_rejoins_the_spine(monkeypatch, tmp_path):
    """develop_plugin (ADR 0096 D5): the coder is dispatched with a per-call scoped
    copy (workdir = the plugin dir, manage_git off, fresh session, teardown), then
    the host re-joins the spine at test (+ reload when live). No BackgroundManager
    wired here → the inline degrade path (the ADR 0050 fallback), so the whole
    spine runs in the call."""
    import plugins.delegates as delegates_mod
    from plugins.delegates import adapters as adapters_mod
    from runtime.state import STATE

    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Coded Up", "enable": False}))
    pdir = out_root / "coded-up"

    monkeypatch.setattr(delegates_mod, "_load_delegates_config", lambda: [_acp_raw("proto", tmp_path)])
    fake = _FakeAcpAdapter()
    monkeypatch.setitem(adapters_mod.ADAPTERS, "acp", fake)
    monkeypatch.setattr(STATE, "graph", None, raising=False)
    monkeypatch.setattr(STATE, "background_mgr", None, raising=False)
    verified = _stub_pytest_run(monkeypatch, mod)

    dev = mod._build_develop_tool({"target_dir": str(out_root)})
    out = _run(dev.ainvoke({"plugin_id": "coded-up", "instructions": "add a frobnicate tool"}))

    scoped = fake.calls["delegate"]
    assert scoped.workdir == str(pdir)  # per-call override, registry untouched
    assert getattr(scoped, "manage_git", False) is False  # devkit owns the lifecycle
    assert fake.calls["forgot"] and fake.calls["torn"]  # fresh session + reaped subprocess
    assert "add a frobnicate tool" in fake.calls["prompt"]
    assert "edit ONLY files inside it" in fake.calls["prompt"]
    assert "done: implemented the feature" in out
    assert "— test_plugin —" in out  # re-joined the spine at *test*
    assert verified == [pdir] and "stubbed runner" in out.split("— test_plugin —", 1)[1]
    assert "reload skipped (no live agent)" in out


class _FakeBgManager:
    """Records spawn_work calls WITHOUT running the work — the test asserts the
    detach happened, then awaits the captured coroutine itself to see the spine."""

    def __init__(self):
        self.calls = []

    async def spawn_work(self, *, origin_session, kind, description, work, detail="", **kw):
        self.calls.append(
            {"origin_session": origin_session, "kind": kind, "description": description, "detail": detail, "work": work}
        )
        return "job-dev42"


def test_develop_plugin_backgrounds_through_the_manager(monkeypatch, tmp_path):
    """develop_plugin with a BackgroundManager wired (ADR 0050): the call returns a
    job handle IMMEDIATELY — no coder dispatch inline — and the queued work, when it
    runs, does the coder dispatch AND still re-joins the spine at test (+ reload)."""
    import plugins.delegates as delegates_mod
    from plugins.delegates import adapters as adapters_mod
    from runtime.state import STATE

    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Bg Built", "enable": False}))

    monkeypatch.setattr(delegates_mod, "_load_delegates_config", lambda: [_acp_raw("proto", tmp_path)])
    fake = _FakeAcpAdapter()
    monkeypatch.setitem(adapters_mod.ADAPTERS, "acp", fake)
    monkeypatch.setattr(STATE, "graph", None, raising=False)
    mgr = _FakeBgManager()
    monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)
    verified = _stub_pytest_run(monkeypatch, mod)

    dev = mod._build_develop_tool({"target_dir": str(out_root)})
    out = _run(dev.ainvoke({"plugin_id": "bg-built", "instructions": "add a frobnicate tool"}))

    # Returned immediately with the handle — the coder was NOT dispatched inline.
    assert "job-dev42" in out and "END my turn" in out
    assert "delegate" not in fake.calls
    assert len(mgr.calls) == 1
    call = mgr.calls[0]
    assert call["kind"] == "develop"
    assert "proto" in call["description"] and "bg-built" in call["description"]
    assert call["detail"] == "add a frobnicate tool"

    # The queued work, when awaited, dispatches the coder and re-joins the spine.
    result = _run(call["work"]())
    assert fake.calls["forgot"] and fake.calls["torn"]
    assert fake.calls["delegate"].workdir == str(out_root / "bg-built")
    assert "done: implemented the feature" in result
    assert "— test_plugin —" in result
    assert verified == [out_root / "bg-built"] and "stubbed runner" in result.split("— test_plugin —", 1)[1]
    assert "reload skipped (no live agent)" in result


def test_develop_plugin_without_delegate_names_the_fix(monkeypatch, tmp_path):
    import plugins.delegates as delegates_mod

    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Lonely", "enable": False}))
    monkeypatch.setattr(delegates_mod, "_load_delegates_config", lambda: [])
    dev = mod._build_develop_tool({"target_dir": str(out_root)})
    out = _run(dev.ainvoke({"plugin_id": "lonely", "instructions": "do a thing"}))
    assert out.startswith("✗") and "no `acp` coding delegate configured" in out


def test_register_plugin_project_appends_scoped_entry(monkeypatch, tmp_path):
    """register_plugin_project (ADR 0096 D6): appends a {name, path, write} entry to
    the ADR 0095 registry (preserving existing entries), carries github when given,
    and reads default_branch off a git_init scaffold."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Grad Uate", "git_init": True, "enable": False}))
    pdir = out_root / "grad-uate"

    import server.agent_init as agent_init
    from runtime.state import STATE

    class _Cfg:
        projects = [{"name": "existing", "path": "/elsewhere"}]

    captured: dict = {}

    def _fake_apply(config=None, soul=None, layer="agent"):
        captured["config"] = config
        return (True, [])

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "graph_config", _Cfg(), raising=False)
    monkeypatch.setattr(agent_init, "_apply_settings_changes", _fake_apply)

    reg = mod._build_register_project_tool({"target_dir": str(out_root)})
    out = _run(reg.ainvoke({"plugin_id": "grad-uate", "github": "protoLabsAI/grad-uate"}))
    assert out.startswith("✓ registered")
    projects = captured["config"]["projects"]
    assert projects[0] == {"name": "existing", "path": "/elsewhere"}  # preserved
    entry = projects[1]
    assert entry["name"] == "grad-uate" and entry["path"] == str(pdir) and entry["write"] is True
    assert entry["github"] == "protoLabsAI/grad-uate"
    assert entry.get("default_branch")  # a git_init scaffold has a branch to read

    # idempotent: registering again is a no-op, not a duplicate
    registered = projects

    class _Cfg2:
        projects = registered

    monkeypatch.setattr(STATE, "graph_config", _Cfg2(), raising=False)
    assert "already registered" in _run(reg.ainvoke({"plugin_id": "grad-uate"}))


def test_register_plugin_project_refuses_bad_input(monkeypatch, tmp_path):
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "out"
    out_root.mkdir()
    scaffold = mod._build_scaffold_tool({"target_dir": str(out_root)})
    _run(scaffold.ainvoke({"name": "Fenced", "enable": False}))

    from runtime.state import STATE

    reg = mod._build_register_project_tool({"target_dir": str(out_root)})
    # unknown id → fence refusal (only real plugin dirs are addressable)
    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    assert "✗" in _run(reg.ainvoke({"plugin_id": "not-a-plugin"}))
    # malformed github
    assert "owner/repo" in _run(reg.ainvoke({"plugin_id": "fenced", "github": "not a repo!"}))
    # no live agent
    monkeypatch.setattr(STATE, "graph", None, raising=False)
    assert "not running" in _run(reg.ainvoke({"plugin_id": "fenced"}))


def test_projects_config_write_validates_end_to_end(monkeypatch, tmp_path):
    """The one integration risk: `_apply_settings_changes(config={"projects": [...]})`
    must pass config validation and land the list in the YAML leaf — the registry's
    first runtime write path (ADR 0095 had no POST)."""
    import graph.config_io as cio
    import server.agent_init as ai

    leaf = tmp_path / "langgraph-config.yaml"
    leaf.write_text("model:\n  name: m\n")
    monkeypatch.setattr(cio, "config_yaml_path", lambda: leaf)
    monkeypatch.setattr(cio, "secrets_yaml_path", lambda: tmp_path / "secrets.yaml")
    monkeypatch.setattr(ai, "_reload_langgraph_agent", lambda: (True, "reloaded"))
    import server.settings_apply as sa  # the moved apply path's collaborator lives there (#3848)

    monkeypatch.setattr(sa, "_sync_autostart_with_config", lambda *_a, **_k: None)

    entry = {"name": "grad-uate", "path": str(tmp_path), "write": True, "github": "o/r"}
    ok, msgs = ai._apply_settings_changes(config={"projects": [entry]})
    assert ok, msgs

    import yaml as _yaml

    doc = _yaml.safe_load(leaf.read_text())
    assert doc["projects"] == [entry]


def test_live_enable_flags_a_silent_noop_plugin(monkeypatch):
    """Live QA 2026-08-07: a model-authored register() that RETURNED tools instead of
    calling registry.register_tool loads cleanly with ZERO contributions — and every
    message called it live, so the agent couldn't self-correct. 'Loaded' alone is not
    success: the message must say it registered nothing and name the contract."""
    mod = _load_devkit_module(None)
    import server.agent_init as agent_init
    from runtime.state import STATE

    class _Cfg:
        plugins_enabled: list = []
        plugins_disabled: list = []

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "graph_config", _Cfg(), raising=False)
    monkeypatch.setattr(agent_init, "_apply_settings_changes", lambda **k: (True, []))
    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [{"id": "noop-one", "enabled": True, "loaded": True, "tools": [], "skills": 0}],
        raising=False,
    )
    out = _run(mod.enable_plugin.ainvoke({"plugin_id": "noop-one"}))
    assert "registered NOTHING" in out and "registry.register_tool" in out


def test_reload_flags_silent_noop_only_under_devkit_roots(monkeypatch, tmp_path):
    """The zero-contribution sweep is scoped to plugins in the devkit's dirs — a
    bundled plugin contributing only meta-invisible surface (middleware, late-tool
    factories, e.g. execute_code) must not trip it."""
    from graph.plugins import scaffold as scaffold_mod

    mod = _load_devkit_module(tmp_path)
    root = tmp_path / "live-plugins"
    (root / "quiet-one").mkdir(parents=True)
    (root / "quiet-one" / "protoagent.plugin.yaml").write_text("id: quiet-one\nname: Q\nversion: 0.0.1\n")
    monkeypatch.setattr(scaffold_mod, "live_plugins_dir", lambda: root)

    import server.agent_init as agent_init
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(agent_init, "_apply_settings_changes", lambda **k: (True, []))
    monkeypatch.setattr(
        STATE,
        "plugin_meta",
        [
            {"id": "quiet-one", "enabled": True, "loaded": True, "tools": [], "skills": 0},
            # loaded, zero visible contributions, but NOT under the devkit roots (a
            # bundled late-tools plugin) — must stay unflagged.
            {"id": "execute_code", "enabled": True, "loaded": True, "tools": [], "skills": 0},
        ],
        raising=False,
    )
    out = _run(mod.reload_plugins.ainvoke({}))
    assert "quiet-one" in out and "registered NOTHING" in out
    assert "execute_code" not in out


# ── lifecycle tools (#2719) — install / update / disable / uninstall / verify ──


_TRUSTING = type("_Cfg", (), {"plugins_trust_unverified": True})()  # ADR 0071 D3: every source trusted


def _install_result(**over):
    from types import SimpleNamespace

    base = dict(
        summary={"id": "demo"},
        installed_ids=["demo"],
        enabled=["demo"],
        reloaded=True,
        enable_error=None,
        load_errors={},
        mcp_seeded=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_install_plugin_tool_reports_live_and_load_errors(monkeypatch):
    mod = _load_devkit_module(None)
    import ops.plugins as op
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "graph_config", _TRUSTING, raising=False)

    async def fake_install(url, ref=None, **kw):
        assert kw["by"] == "devkit" and kw["activate"] is True
        return _install_result(load_errors={"demo": "No module named 'leftpad'"})

    monkeypatch.setattr(op, "install_and_activate", fake_install)
    out = _run(mod.install_plugin.ainvoke({"url": "https://x/demo"}))
    assert "installed" in out and "enabled + live: demo" in out
    assert "FAILED to load" in out and "leftpad" in out  # honest per #2716
    # …and a source the operator never trusted is refused before anything is fetched
    monkeypatch.setattr(STATE, "graph_config", None, raising=False)
    assert "not installed" in _run(mod.install_plugin.ainvoke({"url": "https://x/demo"}))


def test_install_plugin_tool_fetch_only_without_graph(monkeypatch):
    mod = _load_devkit_module(None)
    import ops.plugins as op
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", None, raising=False)
    monkeypatch.setattr(STATE, "graph_config", _TRUSTING, raising=False)

    async def fake_install(url, ref=None, **kw):
        assert kw["apply_settings"] is None  # no live applier → ops skips activation
        return _install_result(enabled=[], reloaded=False)

    monkeypatch.setattr(op, "install_and_activate", fake_install)
    out = _run(mod.install_plugin.ainvoke({"url": "https://x/demo"}))
    assert "fetched only" in out and "no live agent" in out


def test_update_plugin_tool_routes_bundles_to_update_bundle(monkeypatch):
    mod = _load_devkit_module(None)
    import ops.plugins as op
    from graph.plugins import installer

    monkeypatch.setattr(installer, "bundle_entry", lambda bid: {"id": bid})

    async def fake_update(bid, **kw):
        from types import SimpleNamespace

        return SimpleNamespace(
            install=_install_result(installed_ids=["a", "b"]), removed_members=["dead"], retire_error=None
        )

    monkeypatch.setattr(op, "update_bundle", fake_update)
    out = _run(mod.update_plugin.ainvoke({"plugin_id": "stacky"}))
    assert "updated bundle stacky" in out and "2 member(s) re-pinned" in out
    assert "retired" in out and "dead" in out


def test_update_plugin_tool_unknown_id(monkeypatch):
    mod = _load_devkit_module(None)
    from graph.plugins import installer

    monkeypatch.setattr(installer, "bundle_entry", lambda bid: None)
    monkeypatch.setattr(installer, "list_installed", lambda: [])
    out = _run(mod.update_plugin.ainvoke({"plugin_id": "ghost"}))
    assert "not an installed plugin or bundle" in out


def test_uninstall_plugin_tool_single_without_graph(monkeypatch):
    mod = _load_devkit_module(None)
    from graph.plugins import installer, loader
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", None, raising=False)
    removed: list[str] = []
    monkeypatch.setattr(installer, "bundle_entry", lambda bid: None)
    monkeypatch.setattr(installer, "uninstall", lambda pid, purge=False: removed.append(pid))
    purged: list[str] = []
    monkeypatch.setattr(loader, "purge_plugin_modules", lambda pid: purged.append(pid))
    out = _run(mod.uninstall_plugin.ainvoke({"plugin_id": "demo"}))
    assert removed == ["demo"] and purged == ["demo"]
    assert "uninstalled demo" in out and "no live agent" in out  # honest about the reload


def test_disable_plugin_tool_needs_live_graph(monkeypatch):
    mod = _load_devkit_module(None)
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", None, raising=False)
    out = _run(mod.disable_plugin.ainvoke({"plugin_id": "demo"}))
    assert out.startswith("✗") and "no live agent" in out


def test_verify_bundle_tool_flags_archetype_problems(monkeypatch):
    mod = _load_devkit_module(None)
    import ops.plugins as op

    async def fake_peek(url, ref=None):
        return {
            "kind": "bundle",
            "id": "stacky",
            "name": "Stacky",
            "members": [
                {"id": "a", "builtin": False, "ref": "v1"},
                {"id": "b", "builtin": False, "ref": None, "error": "manifest unreadable"},
            ],
            "mcp": [{"template": {"name": "github"}}],
            "secrets": [{"key": "token"}],
            "archetype": {"label": "", "souls": "typo"},
        }

    monkeypatch.setattr(op, "peek_bundle", fake_peek)
    out = _run(mod.verify_bundle.ainvoke({"url": "https://x/stacky"}))
    assert "bundle stacky" in out and "member a (v1)" in out
    assert "manifest unreadable" in out
    assert "seeds MCP: github" in out and "declares secrets: token" in out
    assert "unknown key(s): souls" in out and "no label" in out


def test_verify_bundle_tool_rejects_non_bundle(monkeypatch):
    mod = _load_devkit_module(None)
    import ops.plugins as op

    async def fake_peek(url, ref=None):
        return {"kind": "plugin", "id": "solo"}

    monkeypatch.setattr(op, "peek_bundle", fake_peek)
    out = _run(mod.verify_bundle.ainvoke({"url": "https://x/solo"}))
    assert out.startswith("✗") and "not a bundle repo" in out


# ── 2735 review follow-through ─────────────────────────────────────────────────


@pytest.mark.parametrize("recorded", ["v1.0.0", ""])
def test_update_plugin_single_release_tag_success(monkeypatch, recorded):
    """The success branch the 2735 review called untested: release-tag bump via
    check_plugin_update → force reinstall → module purge → live reload."""
    mod = _load_devkit_module(None)
    from graph.plugins import installer, loader

    monkeypatch.setattr(installer, "bundle_entry", lambda bid: None)
    monkeypatch.setattr(
        installer,
        "list_installed",
        lambda: [{"id": "demo", "source_url": "https://x/demo", "requested_ref": recorded, "resolved_sha": "a" * 40}],
    )
    monkeypatch.setattr(installer, "check_plugin_update", lambda e: {"latest_ref": "v2.0.0"})
    seen: dict = {}

    def fake_install(url, ref=None, **k):
        seen["ref"] = ref
        return {"id": "demo", "resolved_sha": "b" * 40}

    monkeypatch.setattr(installer, "install", fake_install)
    purged: list[str] = []
    monkeypatch.setattr(loader, "purge_plugin_modules", lambda pid: purged.append(pid))
    monkeypatch.setattr(mod, "_live_apply", lambda updates: (True, "applied"))

    out = _run(mod.update_plugin.ainvoke({"plugin_id": "demo"}))
    assert seen["ref"] == "v2.0.0"  # immutable tag → newest semver, not the recorded one
    assert purged == ["demo"] and "reloaded live" in out and "bbbbbbbbbb" in out


def test_disable_plugin_refuses_builtins(monkeypatch):
    """A builtin ALWAYS loads (loader ignores plugins.disabled) — the old path wrote
    config, reloaded, and reported a false '✓ disabled' (2735 cross-file finding)."""
    mod = _load_devkit_module(None)
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "plugin_meta", [{"id": "delegates", "builtin": True, "loaded": True}], raising=False)
    out = _run(mod.disable_plugin.ainvoke({"plugin_id": "delegates"}))
    assert out.startswith("✗") and "built-in" in out


def test_install_plugin_reload_failure_is_not_fetched_only(monkeypatch):
    """enabled=[] + enable_error is a RELOAD FAILURE, not a fetch-only install — the
    old message said 'fetched only (activate=False)' beside the ⚠ line (2735 review)."""
    mod = _load_devkit_module(None)
    import ops.plugins as op
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "graph_config", _TRUSTING, raising=False)

    async def fake_install(url, ref=None, **kw):
        return _install_result(enabled=[], reloaded=False, enable_error="graph compile failed")

    monkeypatch.setattr(op, "install_and_activate", fake_install)
    out = _run(mod.install_plugin.ainvoke({"url": "https://x/demo"}))
    assert "activate=False" not in out
    assert "enable-reload failed" in out and "graph compile failed" in out


def test_live_apply_guards_a_raising_reload(monkeypatch):
    """The headline _live_apply fix, regression-tested (2741 review): a RAISING
    reload comes back as a clean (False, reason) through a tool, never an
    unhandled error."""
    import sys
    import types

    mod = _load_devkit_module(None)
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    monkeypatch.setattr(STATE, "plugin_meta", [{"id": "demo", "loaded": True}], raising=False)
    monkeypatch.setattr(
        STATE, "graph_config", types.SimpleNamespace(plugins_enabled=["demo"], plugins_disabled=[]), raising=False
    )

    fake = types.ModuleType("server.agent_init")

    def _boom(config=None, soul=None):
        raise OSError("disk full writing langgraph-config.yaml")

    fake._apply_settings_changes = _boom
    monkeypatch.setitem(sys.modules, "server.agent_init", fake)

    out = _run(mod.disable_plugin.ainvoke({"plugin_id": "demo"}))
    assert out.startswith("✗") and "disk full" in out  # clean failure, not a crash


def test_ops_applier_guards_a_raising_reload(monkeypatch):
    """Same guard on the applier handed to the OPS layer (2741 review): a reload
    raising inside ops.uninstall_bundle must not escape uninstall_plugin."""
    import sys
    import types

    mod = _load_devkit_module(None)
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    fake = types.ModuleType("server.agent_init")

    def _boom(config=None, soul=None):
        raise RuntimeError("reload exploded")

    fake._apply_settings_changes = _boom
    monkeypatch.setitem(sys.modules, "server.agent_init", fake)

    applier = mod._ops_applier()
    ok, msgs = applier(None)
    assert ok is False and any("reload exploded" in str(m) for m in msgs)


# ── skill frontmatter gate (#reddit incident): execution + verification ────────

GOOD_SKILL = "---\nname: greeter\ndescription: Say hello when asked.\n---\n\n# Greeter\nSay hi.\n"
BAD_SKILL = "# Greeter\nSay hi — no frontmatter at all.\n"


def test_write_file_refuses_a_skill_the_loader_would_skip(tmp_path):
    """Execution-side gate: a frontmatter-less SKILL.md is refused AT WRITE TIME with
    the loader's own reasons (graph.skills.loader.skill_md_problems — single source,
    not a mirror), so the silent skills-never-load failure can't be authored."""
    mod = _load_devkit_module(tmp_path)
    out_root = tmp_path / "plugins"
    out_root.mkdir()
    _run(mod._build_scaffold_tool({"target_dir": str(out_root)}).ainvoke({"name": "Sk", "enable": False}))
    tools = {t.name: t for t in mod._build_file_tools({"target_dir": str(out_root)})}

    out = tools["plugin_write_file"].invoke(
        {"plugin_id": "sk", "path": "skills/greeter/SKILL.md", "content": BAD_SKILL}
    )
    assert "✗" in out and "SKIPPED by the skills loader" in out and "frontmatter" in out
    assert not (out_root / "sk" / "skills" / "greeter" / "SKILL.md").exists()  # refused = not written

    ok = tools["plugin_write_file"].invoke(
        {"plugin_id": "sk", "path": "skills/greeter/SKILL.md", "content": GOOD_SKILL}
    )
    assert ok.startswith("✓")
    # OUTSIDE skills/ the loader may never read it — write succeeds with an
    # advisory instead of a false refusal (fixtures/vendored copies stay writable).
    noted = tools["plugin_write_file"].invoke({"plugin_id": "sk", "path": "fixtures/SKILL.md", "content": BAD_SKILL})
    assert noted.startswith("✓") and "frontmatter problems" in noted
    assert (out_root / "sk" / "fixtures" / "SKILL.md").exists()
    # a non-skill markdown file is untouched by the gate
    assert (
        tools["plugin_write_file"]
        .invoke({"plugin_id": "sk", "path": "notes.md", "content": "# no frontmatter"})
        .startswith("✓")
    )


def test_verify_plugin_lints_skills_before_pytest(tmp_path, monkeypatch):
    """Verification-side gate: _verify_plugin (test_plugin + develop_plugin's re-join)
    fails loudly on a skill the loader would skip — naming the file — instead of
    letting a green pytest suite hide a skill that never loads."""
    mod = _load_devkit_module(tmp_path)
    pdir = tmp_path / "p"
    (pdir / "skills" / "broken").mkdir(parents=True)
    (pdir / "protoagent.plugin.yaml").write_text("id: p\nname: P\n")
    (pdir / "skills" / "broken" / "SKILL.md").write_text(BAD_SKILL)
    (pdir / "skills" / "fine").mkdir(parents=True)
    (pdir / "skills" / "fine" / "SKILL.md").write_text(GOOD_SKILL)
    monkeypatch.setattr(mod, "_run_pytest", lambda p: "✓ 3 passed")

    out = mod._verify_plugin(pdir)
    assert out.startswith("✗ skill lint")
    assert "skills/broken/SKILL.md" in out and "frontmatter" in out
    assert "skills/fine" not in out  # only the broken one is named
    assert "✓ 3 passed" in out  # pytest still runs and reports

    # nested grouping folders are discovered recursively, like the loader
    (pdir / "skills" / "group" / "deep").mkdir(parents=True)
    (pdir / "skills" / "group" / "deep" / "SKILL.md").write_text(BAD_SKILL)
    assert "skills/group/deep/SKILL.md" in mod._verify_plugin(pdir)

    # outside skills/: advisory note, never a ✗ failure (fixture/vendored copies)
    (pdir / "fixtures").mkdir()
    (pdir / "fixtures" / "SKILL.md").write_text(BAD_SKILL)
    (pdir / "skills" / "broken" / "SKILL.md").write_text(GOOD_SKILL)
    (pdir / "skills" / "group" / "deep" / "SKILL.md").write_text(GOOD_SKILL)
    out = mod._verify_plugin(pdir)
    assert not out.startswith("✗") and "note: SKILL.md outside skills/" in out
    assert "fixtures/SKILL.md" in out and "✓ 3 passed" in out

    (pdir / "fixtures" / "SKILL.md").write_text(GOOD_SKILL)
    assert mod._verify_plugin(pdir) == "✓ 3 passed"  # clean lint adds nothing


def test_skill_md_problems_is_the_loader_contract(tmp_path):
    """The validator and the loader agree BY EXECUTION, not just construction:
    for every case, problems == [] exactly when parse_skill_md returns a skill."""
    from graph.skills.loader import parse_skill_md, skill_md_problems

    cases = [
        GOOD_SKILL,
        BAD_SKILL,
        "---\nname: x\n---\nbody",  # missing description
        "---\n- not\n- a\n- mapping\n---\nbody",  # frontmatter not a mapping
        "---\nname: [unclosed\n---\nbody",  # YAML error
        "---\nname: ok\ndescription: fine\nslash: go\n---\nbody",  # extras are fine
    ]
    for i, text in enumerate(cases):
        f = tmp_path / f"case{i}" / "SKILL.md"
        f.parent.mkdir()
        f.write_text(text, encoding="utf-8")
        problems = skill_md_problems(text)
        parsed = parse_skill_md(f)
        assert (parsed is not None) == (problems == []), (i, problems, parsed)


def test_install_plugin_names_required_deps_still_missing(monkeypatch, tmp_path):
    """Install never pips (on the desktop app too, since the consent dialog), so the agent
    tool must say what's missing instead of reporting a plugin ready that can't import."""
    from graph.plugins import installer
    from graph.plugins.manifest import load_manifest

    mod = _load_devkit_module(tmp_path)
    d = tmp_path / "widgets"
    d.mkdir()
    (d / "protoagent.plugin.yaml").write_text(
        "id: widgets\nname: Widgets\nrequires_pip:\n  - definitely-not-real-xyz>=1\n"
        "  - {pkg: 'also-not-real-xyz>=1', optional: true}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(installer, "effective_copies", lambda: {"widgets": load_manifest(d)})
    lines = mod._deps_still_needed(["widgets", "unknown"])
    assert len(lines) == 1
    assert "widgets needs Python package(s) not installed yet: definitely-not-real-xyz>=1" in lines[0]
    assert "also-not-real" not in lines[0]  # optional ones aren't a blocker
    assert mod._deps_still_needed([]) == []


def test_scaffold_tool_bus_and_defaults(tmp_path):
    mod = _load_devkit_module(tmp_path)
    scaffold = mod._build_scaffold_tool({"target_dir": str(tmp_path)})
    out = _run(scaffold.ainvoke({"name": "Bus Tool", "with_view": "bus", "enable": False}))
    assert "scaffolded" in out
    assert (tmp_path / "bus-tool/views/main.html").is_file()
    assert (tmp_path / "bus-tool/tests/test_bus_view.py").is_file()
    assert (tmp_path / "bus-tool/skills/bus-tool-skill/SKILL.md").is_file()


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("custom_root", [False, True])
def test_pass_stamp_and_reload_warning(monkeypatch, tmp_path, custom_root):
    import json
    from datetime import datetime
    from types import SimpleNamespace

    import graph.sdk as sdk
    import server.agent_init as agent_init
    from runtime.state import STATE

    mod = _load_devkit_module(tmp_path)
    root = tmp_path / "plugins"
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(sdk, "plugin_store", lambda *a, **kw: store)
    monkeypatch.setattr(mod.scaffold, "live_plugins_dir", lambda: tmp_path / "live" if custom_root else root)
    config = {"target_dir": str(root)}
    mod._REGISTRY = SimpleNamespace(config=config)
    mod.scaffold.scaffold_plugin("Stamp", target_dir=str(root), with_skill=False)
    pdir = root / "stamp"
    monkeypatch.setattr(STATE, "graph", object(), raising=False)
    # Warnings must survive the existing load-failure reporting branch too.
    monkeypatch.setattr(STATE, "plugin_meta", [{"id": "broken", "enabled": True, "loaded": False}], raising=False)
    calls = []
    monkeypatch.setattr(agent_init, "_apply_settings_changes", lambda: (calls.append(True) or True, []))
    assert "stamp changed since" in _run(mod.reload_plugins.ainvoke({}))
    tp = mod._build_test_tool(config)
    out = _run(tp.ainvoke({"plugin_id": "stamp"}))
    assert "✓ tests passed" in out
    assert "warn: tools-without-skills" in out
    assert "Add skills/<name>/SKILL.md" in out
    stamp = json.loads(mod._pass_stamp_path(pdir).read_text())
    assert stamp["fingerprint"] == plugin_loader._source_fingerprint(pdir)
    assert datetime.fromisoformat(stamp["passed_at"]).tzinfo is not None
    # A fresh module must read the persisted stamp, not depend on process globals.
    fresh = _load_devkit_module(tmp_path)
    fresh._REGISTRY = mod._REGISTRY
    assert "stamp changed since" not in _run(fresh.reload_plugins.ainvoke({}))
    writer = next(t for t in mod._build_file_tools(config) if t.name == "plugin_write_file")
    out = writer.invoke({"plugin_id": "stamp", "path": "extra.py", "content": "VALUE = 1\n"})
    assert "now untested until test_plugin('stamp') passes" in out
    out = _run(fresh.reload_plugins.ainvoke({}))
    assert "stamp changed since its tests last passed — run test_plugin('stamp')" in out
    assert "FAILED to load" in out
    assert len(calls) == 3


@pytest.mark.parametrize("outcome", ["✗ tests failed", "✗ no tests collected", "✗ tests timed out"])
def test_unsuccessful_suite_does_not_stamp(monkeypatch, tmp_path, outcome):
    mod = _load_devkit_module(tmp_path)
    mod.scaffold.scaffold_plugin("Fail", target_dir=str(tmp_path), with_skill=False)
    monkeypatch.setattr(mod, "_run_pytest", lambda p: outcome)
    monkeypatch.setattr(mod, "_pass_stamp_path", lambda p: tmp_path / "stamp.json")
    out = mod._verify_plugin(tmp_path / "fail")
    assert outcome in out and "tools-without-skills" in out
    assert not (tmp_path / "stamp.json").exists()


def test_edit_during_suite_is_not_certified(monkeypatch, tmp_path):
    mod = _load_devkit_module(tmp_path)
    mod.scaffold.scaffold_plugin("Race", target_dir=str(tmp_path))

    def run(pdir):
        (pdir / "edited.py").write_text("VALUE = 1\n")
        return "✓ tests passed"

    monkeypatch.setattr(mod, "_run_pytest", run)
    monkeypatch.setattr(mod, "_pass_stamp_path", lambda p: tmp_path / "stamp.json")
    mod._verify_plugin(tmp_path / "race")
    assert not (tmp_path / "stamp.json").exists()


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("custom_root", [False, True])
def test_devkit_directory_code_drift(monkeypatch, tmp_path, custom_root):
    from graph.plugins import scaffold

    root = tmp_path / "plugins"
    scaffold.scaffold_plugin("Drifter", target_dir=str(root), with_tool=False)
    monkeypatch.setattr(scaffold, "live_plugins_dir", lambda: tmp_path / "live" if custom_root else root)
    monkeypatch.setattr(plugin_loader, "_plugin_roots", lambda config: [root])
    monkeypatch.setattr(plugin_loader, "_SOURCE_FINGERPRINTS", {})
    config = _cfg(plugins_enabled=["drifter"], plugin_config={"plugin_devkit": {"target_dir": str(root)}} if custom_root else {})
    assert not (root / "drifter").is_symlink()
    result = load_plugins(config)
    assert next(m for m in result.meta if m["id"] == "drifter")["loaded"]
    assert plugin_loader.code_drift_warning() is None
    (root / "drifter" / "edited.py").write_text("VALUE = 1\n")
    assert "drifter" in plugin_loader.code_drift_warning()
    load_plugins(config)
    assert plugin_loader.code_drift_warning() is None
