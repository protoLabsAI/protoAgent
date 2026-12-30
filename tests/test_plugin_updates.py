"""Plugin update / version-awareness backend (ADR 0027 follow-on).

check_updates() over plugins.lock with `git ls-remote` mocked (behind / up-to-date /
pinned / error + the TTL cache), and the /api/plugins/{id}/update route with the
installer + reload mocked.
"""

from __future__ import annotations

import subprocess
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from graph.plugins import installer

# A real (full) commit SHA and a different "latest" one.
_CUR = "a" * 40
_LATEST = "b" * 40


@pytest.fixture(autouse=True)
def _clear_cache():
    """The ls-remote TTL caches are module-level — wipe them around every test."""
    installer._lsremote_cache.clear()
    installer._lstags_cache.clear()
    yield
    installer._lsremote_cache.clear()
    installer._lstags_cache.clear()


def _lock(monkeypatch, plugins: list[dict], *, bundles: list[dict] | None = None):
    """Make installer._read_lock() return a fixed lock (no disk)."""
    monkeypatch.setattr(
        installer,
        "_read_lock",
        lambda: {"plugins": list(plugins), "bundles": list(bundles or [])},
    )


# ── check_updates() ───────────────────────────────────────────────────────────
def test_behind_when_latest_differs(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: f"{_LATEST}\tHEAD")

    rows = installer.check_updates()
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "demo"
    assert row["current_sha"] == _CUR
    assert row["latest_sha"] == _LATEST
    assert row["behind"] is True
    assert row["pinned"] is False
    assert row["error"] is None


def test_up_to_date_when_latest_equals(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: f"{_CUR}\tHEAD")

    row = installer.check_updates()[0]
    assert row["latest_sha"] == _CUR
    assert row["behind"] is False
    assert row["error"] is None


def test_up_to_date_is_case_insensitive(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR.upper()},
        ],
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: f"{_CUR}\tHEAD")
    assert installer.check_updates()[0]["behind"] is False


def test_pinned_sha_skips_network(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": _CUR, "resolved_sha": _CUR},
        ],
    )
    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        raise AssertionError("ls-remote must NOT run for a pinned plugin")

    monkeypatch.setattr(installer, "_git", _boom)

    row = installer.check_updates()[0]
    assert row["pinned"] is True
    assert row["behind"] is False
    assert row["latest_sha"] is None
    assert row["error"] is None
    assert called["n"] == 0


def test_empty_ref_uses_head(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "", "resolved_sha": _CUR},
        ],
    )
    seen: list[tuple] = []

    def _git(*args, **kw):
        seen.append(args)
        return f"{_LATEST}\tHEAD"

    monkeypatch.setattr(installer, "_git", _git)
    row = installer.check_updates()[0]
    assert row["behind"] is True
    # empty requested_ref → ls-remote <url> HEAD
    assert seen[0] == ("ls-remote", "https://x/y.git", "HEAD")


def test_annotated_tag_compares_peeled_commit(monkeypatch):
    """An ANNOTATED tag lists twice in ``ls-remote --tags`` — the bare ref (tag-object
    SHA, never equal to the lock's commit SHA) and the peeled ``^{}`` line. The peeled
    commit must win the moved-tag compare (ADR 0049), else a permanent false "behind"."""
    tag_object = "c" * 40
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "v1.2.3", "resolved_sha": _CUR},
        ],
    )
    seen: list[tuple] = []

    def _git(*args, **kw):
        seen.append(args)
        return f"{tag_object}\trefs/tags/v1.2.3\n{_CUR}\trefs/tags/v1.2.3^{{}}"

    monkeypatch.setattr(installer, "_git", _git)
    row = installer.check_updates()[0]
    assert row["latest_sha"] == _CUR
    assert row["behind"] is False
    # a release-tag pin lists the remote's TAGS (one call) instead of ls-remoting
    # the immutable tag itself — that's what makes newer releases visible at all
    assert seen[0] == ("ls-remote", "--tags", "https://x/y.git")


def test_moved_lightweight_tag_still_reads_as_behind(monkeypatch):
    """No NEWER release, but the SAME tag re-pointed at a different commit (a
    force-moved lightweight tag) — the moved-tag compare stays in force."""
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "v2.0.0", "resolved_sha": _CUR},
        ],
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: f"{_LATEST}\trefs/tags/v2.0.0")
    row = installer.check_updates()[0]
    assert row["latest_sha"] == _LATEST
    assert row["behind"] is True
    assert row["latest_ref"] is None  # same tag, new commit — not a tag move


def test_release_tag_pin_reports_newer_semver_tag(monkeypatch):
    """The pin-lifecycle signal (ADR 0049): a release-tag pin is 'behind' when a NEWER
    semver tag exists — the immutable tag itself can never show it. Ordering is
    numeric (v0.14.10 > v0.14.3), peeled SHAs win, prerelease/junk tags are ignored."""
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "v0.14.2", "resolved_sha": _CUR},
        ],
    )
    out = "\n".join(
        [
            f"{_CUR}\trefs/tags/v0.14.2",
            f"{'d' * 40}\trefs/tags/v0.14.3",
            f"{'e' * 40}\trefs/tags/v0.14.10",  # annotated: tag object…
            f"{_LATEST}\trefs/tags/v0.14.10^{{}}",  # …and the peeled commit, which wins
            f"{'f' * 40}\trefs/tags/v0.15.0-rc1",  # prerelease — not a release tag
            f"{'0' * 40}\trefs/tags/nightly",  # non-semver — ignored
        ]
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: out)
    row = installer.check_updates()[0]
    assert row["behind"] is True
    assert row["latest_ref"] == "v0.14.10"
    assert row["latest_sha"] == _LATEST


@pytest.mark.parametrize(
    "ref, installed, tags, behind, latest_ref",
    [
        ("", "1.2.0", ["v1.2.0"], False, None),  # only unreleased commits since
        ("", "1.3.0", ["v1.2.0"], False, None),  # the installed code is ahead of the last release
        ("", "1.9.0", ["v1.9.0", "v1.10.0"], True, "v1.10.0"),
        ("", "1.2.0+build.7", ["v1.3.0"], True, "v1.3.0"),
        ("", "1.2.0", [], True, None),  # no releases: follow commits
        ("", None, ["v1.2.0"], True, None),  # no installed copy, such as a bundle
        ("main", "1.2.0", ["v1.2.0", "v1.3.0"], True, None),  # a chosen branch
    ],
)
def test_a_plugin_without_a_ref_follows_releases(monkeypatch, tmp_path, ref, installed, tags, behind, latest_ref):
    _lock(monkeypatch, [{"id": "demo", "source_url": "https://x/y.git", "requested_ref": ref, "resolved_sha": _CUR}])
    monkeypatch.setattr(installer, "live_plugins_dir", lambda: tmp_path)
    if installed:
        (tmp_path / "demo").mkdir()
        (tmp_path / "demo/protoagent.plugin.yaml").write_text(f"id: demo\nname: Demo\nversion: {installed}\n")
    listing = "\n".join(f"{_LATEST}\trefs/tags/{t}" for t in tags)
    monkeypatch.setattr(installer, "_git", lambda *a, **k: listing if "--tags" in a else f"{_LATEST}\tHEAD")
    row = installer.check_updates()[0]
    assert (row["behind"], row["latest_ref"], row["error"]) == (behind, latest_ref, None)


@pytest.mark.parametrize("error", [None, "ls-remote timed out"])
def test_an_update_never_falls_back_to_unreleased_code(monkeypatch, error):
    entry = {"id": "demo", "source_url": "https://x/y.git", "requested_ref": ""}
    monkeypatch.setattr(
        installer, "check_plugin_update", lambda e: {"behind": False, "latest_ref": None, "error": error}
    )
    with pytest.raises(installer.InstallError, match=error or "already up to date"):
        installer.update_ref(entry)


def test_release_tag_pin_with_no_newer_tag_is_up_to_date(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "v0.14.2", "resolved_sha": _CUR},
        ],
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: f"{_CUR}\trefs/tags/v0.14.2")
    row = installer.check_updates()[0]
    assert row["behind"] is False
    assert row["latest_ref"] is None


def test_error_when_ls_remote_fails(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )

    def _git(*a, **k):
        raise installer.InstallError("git ls-remote failed: could not read from remote")

    monkeypatch.setattr(installer, "_git", _git)
    row = installer.check_updates()[0]
    assert row["latest_sha"] is None
    assert row["behind"] is False
    assert "ls-remote failed" in row["error"]


def test_error_on_timeout(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )

    def _git(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git ls-remote", timeout=5.0)

    monkeypatch.setattr(installer, "_git", _git)
    row = installer.check_updates()[0]
    assert row["error"] is not None
    assert "timed out" in row["error"]
    assert row["behind"] is False


def test_error_when_no_source_url(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )

    def _boom(*a, **k):
        raise AssertionError("must not ls-remote a sourceless entry")

    monkeypatch.setattr(installer, "_git", _boom)
    row = installer.check_updates()[0]
    assert "no source_url" in row["error"]
    assert row["behind"] is False


def test_error_when_no_remote_sha_resolved(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "nope", "resolved_sha": _CUR},
        ],
    )
    monkeypatch.setattr(installer, "_git", lambda *a, **k: "")  # ref matched nothing
    row = installer.check_updates()[0]
    assert row["latest_sha"] is None
    assert "could not resolve" in row["error"]


# ── TTL cache ─────────────────────────────────────────────────────────────────
def test_ttl_cache_avoids_second_ls_remote(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )
    calls = {"n": 0}

    def _git(*a, **k):
        calls["n"] += 1
        return f"{_LATEST}\tHEAD"

    monkeypatch.setattr(installer, "_git", _git)
    # within the TTL: two checks, only one ls-remote
    installer.check_updates()
    installer.check_updates()
    assert calls["n"] == 1


def test_ttl_cache_expires(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )
    calls = {"n": 0}

    def _git(*a, **k):
        calls["n"] += 1
        return f"{_LATEST}\tHEAD"

    monkeypatch.setattr(installer, "_git", _git)
    monkeypatch.setattr(installer, "_LSREMOTE_TTL_S", 0.0)  # everything is stale
    installer.check_updates()
    installer.check_updates()
    assert calls["n"] == 2


def test_cache_is_keyed_by_source_and_ref(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "a", "source_url": "https://x/y.git", "requested_ref": "main", "resolved_sha": _CUR},
            {"id": "b", "source_url": "https://x/y.git", "requested_ref": "dev", "resolved_sha": _CUR},
            {"id": "c", "source_url": "https://x/z.git", "requested_ref": "main", "resolved_sha": _CUR},
        ],
    )
    calls = {"n": 0}

    def _git(*a, **k):
        calls["n"] += 1
        return f"{_LATEST}\tHEAD"

    monkeypatch.setattr(installer, "_git", _git)
    installer.check_updates()
    installer.check_updates()
    # 3 distinct (url, ref) keys → 3 ls-remotes the first pass, 0 the second
    assert calls["n"] == 3


# ── /api/plugins/{id}/update + /api/plugins/updates routes ───────────────────────
def _client():
    from operator_api.plugin_routes import register_plugin_routes

    app = FastAPI()
    register_plugin_routes(app)
    return TestClient(app)


def _wire_state(monkeypatch, *, enabled, disabled, meta):
    """Fake STATE.graph_config + plugin_meta and the hot-reload apply."""
    captured: dict = {}
    fake = types.ModuleType("server.agent_init")

    def _apply(config=None, soul=None):
        # Resolve a read-modify-write callable the way the real applier does — against
        # the config the last write committed, STATE.graph_config (#2743).
        import runtime.state as _rs

        if callable(config):
            config = config(_rs.STATE.graph_config)
        captured["config"] = config
        # What the real reload does: the saved lists become the committed config, so a
        # later write in the same test reads them, not the pre-write copy.
        plugins = (config or {}).get("plugins") or {}
        for key in ("enabled", "disabled"):
            if key in plugins:
                setattr(_rs.STATE.graph_config, f"plugins_{key}", list(plugins[key]))
        return True, ["reloaded"]

    fake._apply_settings_changes = _apply
    monkeypatch.setitem(sys.modules, "server.agent_init", fake)

    import runtime.state as rs

    cfg = types.SimpleNamespace(plugins_enabled=list(enabled), plugins_disabled=list(disabled))
    monkeypatch.setattr(rs.STATE, "graph_config", cfg, raising=False)
    monkeypatch.setattr(rs.STATE, "plugin_meta", meta, raising=False)
    monkeypatch.setattr(rs.STATE, "plugin_surface_reconcile", None, raising=False)
    monkeypatch.setattr(rs.STATE, "plugin_surfaces_stuck", {}, raising=False)
    monkeypatch.setattr(rs.STATE, "plugin_surfaces_started", False, raising=False)
    return captured


def test_updates_route_returns_check_updates(monkeypatch):
    monkeypatch.setattr(
        installer,
        "check_updates",
        lambda: [{"id": "demo", "behind": True, "pinned": False, "error": None}],
    )
    # bundles rides alongside since #2718 — pinned hermetic so the real lock never runs.
    monkeypatch.setattr(installer, "check_bundle_updates", lambda: [])
    body = _client().get("/api/plugins/updates").json()
    assert body == {
        "plugins": [{"id": "demo", "behind": True, "pinned": False, "error": None}],
        "bundles": [],
    }


def test_update_route_reinstalls_and_reloads(monkeypatch):
    _lock(
        monkeypatch,
        [
            {
                "id": "demo",
                "source_url": "https://x/y.git",
                "requested_ref": "main",
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    monkeypatch.setattr(installer, "live_plugins_dir", lambda: __import__("pathlib").Path("/tmp/none"))
    captured = _wire_state(monkeypatch, enabled=["demo"], disabled=[], meta=[{"id": "demo", "views": []}])

    install_calls: list = []

    def _install(url, ref=None, *, force=False, by="cli", allow=None):
        install_calls.append((url, ref, force))
        return {"id": "demo", "version": "0.2.0", "resolved_sha": _LATEST}

    monkeypatch.setattr(installer, "install", _install)

    body = _client().post("/api/plugins/demo/update").json()
    assert body["ok"] is True
    assert body["id"] == "demo"
    assert body["version"] == "0.2.0"
    assert body["resolved_sha"] == _LATEST
    assert body["reloaded"] is True
    assert body["restart_recommended"] is False
    # re-installed at its ref with force
    assert install_calls == [("https://x/y.git", "main", True)]
    # reloaded via the same _apply_settings_changes path the enable route uses
    assert captured["config"]["plugins"]["enabled"] == ["demo"]


@pytest.mark.parametrize("recorded", ["v0.14.2", ""])
def test_update_route_installs_the_newest_release(monkeypatch, recorded):
    """A tag-pinned plugin (requested_ref vX.Y.Z), or one with no ref, must update to the
    check's ``latest_ref`` — re-installing the RECORDED tag is a no-op forever (immutable)."""
    _lock(
        monkeypatch,
        [
            {
                "id": "demo",
                "source_url": "https://x/y.git",
                "requested_ref": recorded,
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    monkeypatch.setattr(installer, "live_plugins_dir", lambda: __import__("pathlib").Path("/tmp/none"))
    _wire_state(monkeypatch, enabled=[], disabled=[], meta=[{"id": "demo", "views": []}])
    monkeypatch.setattr(
        installer,
        "check_plugin_update",
        lambda e: {"id": "demo", "behind": True, "latest_ref": "v0.14.3", "latest_sha": _LATEST},
    )

    monkeypatch.setattr(installer, "installed_version", lambda pid: "0.14.2")
    install_calls: list = []

    def _install(url, ref=None, *, force=False, by="cli", allow=None):
        install_calls.append((url, ref, force))
        return {"id": "demo", "version": "0.14.3", "resolved_sha": _LATEST}

    monkeypatch.setattr(installer, "install", _install)

    body = _client().post("/api/plugins/demo/update").json()
    assert body["ok"] is True and body["version"] == "0.14.3" and body["previous_version"] == "0.14.2"
    assert install_calls == [("https://x/y.git", "v0.14.3", True)]


def test_update_route_tag_pin_without_newer_tag_reinstalls_recorded(monkeypatch):
    """No newer release (or the check errored) → fall back to the recorded tag."""
    _lock(
        monkeypatch,
        [
            {
                "id": "demo",
                "source_url": "https://x/y.git",
                "requested_ref": "v0.14.2",
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    monkeypatch.setattr(installer, "live_plugins_dir", lambda: __import__("pathlib").Path("/tmp/none"))
    _wire_state(monkeypatch, enabled=[], disabled=[], meta=[{"id": "demo", "views": []}])
    monkeypatch.setattr(installer, "check_plugin_update", lambda e: {"id": "demo", "behind": False, "latest_ref": None})

    install_calls: list = []

    def _install(url, ref=None, *, force=False, by="cli", allow=None):
        install_calls.append((url, ref, force))
        return {"id": "demo", "version": "0.14.2", "resolved_sha": _CUR}

    monkeypatch.setattr(installer, "install", _install)
    assert _client().post("/api/plugins/demo/update").json()["ok"] is True
    assert install_calls == [("https://x/y.git", "v0.14.2", True)]


def test_update_route_disabled_plugin_reinstalls_without_reload(monkeypatch):
    _lock(
        monkeypatch,
        [
            {
                "id": "demo",
                "source_url": "https://x/y.git",
                "requested_ref": "main",
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    captured = _wire_state(monkeypatch, enabled=[], disabled=["demo"], meta=[])

    monkeypatch.setattr(
        installer,
        "install",
        lambda *a, **k: {"id": "demo", "version": "0.2.0", "resolved_sha": _LATEST},
    )

    body = _client().post("/api/plugins/demo/update").json()
    assert body["ok"] is True
    assert body["resolved_sha"] == _LATEST
    assert body["reloaded"] is False
    # installed-but-disabled: nothing to reload, _apply not invoked
    assert "config" not in captured


def test_update_route_hot_reloads_a_view_plugin_without_a_restart(monkeypatch):
    # The reload re-mounts its router with the new code (ADR 0096); proven against a
    # real server in tests/test_plugin_lifecycle_real_process.py.
    _lock(
        monkeypatch,
        [
            {
                "id": "boardy",
                "source_url": "https://x/y.git",
                "requested_ref": "main",
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    _wire_state(monkeypatch, enabled=["boardy"], disabled=[], meta=[{"id": "boardy", "views": [{"id": "board"}]}])
    monkeypatch.setattr(
        installer,
        "install",
        lambda *a, **k: {"id": "boardy", "version": "0.2.0", "resolved_sha": _LATEST},
    )
    body = _client().post("/api/plugins/boardy/update").json()
    assert body["reloaded"] is True
    assert body["restart_recommended"] is False


def test_update_route_404_on_unknown_id(monkeypatch):
    _lock(monkeypatch, [])
    _wire_state(monkeypatch, enabled=[], disabled=[], meta=[])
    resp = _client().post("/api/plugins/nope/update")
    assert resp.status_code == 404


def test_update_route_400_on_sourceless_id(monkeypatch):
    _lock(
        monkeypatch,
        [
            {"id": "demo", "source_url": "", "requested_ref": "", "resolved_sha": _CUR, "present": True},
        ],
    )
    _wire_state(monkeypatch, enabled=[], disabled=[], meta=[])
    resp = _client().post("/api/plugins/demo/update")
    assert resp.status_code == 400
    assert "source_url" in resp.json()["detail"]


def test_update_route_400_on_install_error(monkeypatch):
    _lock(
        monkeypatch,
        [
            {
                "id": "demo",
                "source_url": "https://x/y.git",
                "requested_ref": "main",
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    _wire_state(monkeypatch, enabled=["demo"], disabled=[], meta=[])

    def _install(*a, **k):
        raise installer.InstallError("clone failed: network down")

    monkeypatch.setattr(installer, "install", _install)
    resp = _client().post("/api/plugins/demo/update")
    assert resp.status_code == 400
    assert "network down" in resp.json()["detail"]


def test_update_route_purges_stale_module_subtree(monkeypatch):
    """Updating an ENABLED plugin drops its whole sys.modules subtree before the
    reload, so the loader re-execs every file (a multi-file plugin's `from .tools
    import …` would otherwise resolve the cached, stale submodule). Unrelated and
    prefix-sibling modules are left alone (the match is .-boundary-aware)."""
    from graph.plugins.loader import _plugin_module_name

    _lock(
        monkeypatch,
        [
            {
                "id": "demo",
                "source_url": "https://x/y.git",
                "requested_ref": "main",
                "resolved_sha": _CUR,
                "present": True,
            },
        ],
    )
    _wire_state(monkeypatch, enabled=["demo"], disabled=[], meta=[{"id": "demo", "views": []}])
    monkeypatch.setattr(
        installer,
        "install",
        lambda *a, **k: {"id": "demo", "version": "0.2.0", "resolved_sha": _LATEST},
    )

    prefix = _plugin_module_name("demo")  # protoagent_plugin_demo
    other = _plugin_module_name("other")
    sibling = f"{prefix}2"  # shares the string prefix, NOT a submodule
    seeded = [prefix, f"{prefix}.tools", f"{prefix}.sub.deep", sibling, other]
    for name in seeded:
        sys.modules[name] = types.ModuleType(name)
    try:
        body = _client().post("/api/plugins/demo/update").json()
        assert body["reloaded"] is True
        # demo's entire subtree is gone → the reload re-imports it from disk
        assert prefix not in sys.modules
        assert f"{prefix}.tools" not in sys.modules
        assert f"{prefix}.sub.deep" not in sys.modules
        # the .-boundary check spares a sibling with a shared string prefix …
        assert sibling in sys.modules
        # … and an unrelated plugin entirely
        assert other in sys.modules
    finally:
        for name in seeded:
            sys.modules.pop(name, None)
