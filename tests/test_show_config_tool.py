"""The agent can read its own effective config — without reading its own secrets (#2540)."""

from __future__ import annotations

import json
import re

import pytest

from graph.config import LangGraphConfig
from tools.config_tools import (
    _REDACTED,
    _escape_segment,
    _join_path,
    _split_path,
    build_config_tools,
    redact_for_agent,
)


@pytest.fixture
def show_config():
    cfg = LangGraphConfig()
    cfg.mcp_servers = [
        {
            "name": "gh",
            "transport": "stdio",
            "command": "gh-mcp",
            "env": {"GITHUB_TOKEN": "ghp_realtoken", "SOME_FLAG": "1"},
        },
        {
            "name": "remote",
            "transport": "http",
            "url": "https://mcp.example.com",
            "headers": {"Authorization": "Bearer sk-live-abc"},
        },
    ]
    cfg.plugin_config = {"project_board": {"repo": "protoLabsAI/protoAgent", "api_token": "pbt_live"}}
    return build_config_tools(cfg)[0]


@pytest.fixture
def show_config_with_projects():
    cfg = LangGraphConfig()
    cfg.plugin_config = {
        "project_board": {
            "repo": "protoLabsAI/protoAgent",
            "projects": {
                f"proj-{i:03d}": {
                    "repo": f"org/repo-{i:03d}",
                    "status": "active",
                    "api_token": f"pbt_project_{i:03d}",
                }
                for i in range(7)
            },
        }
    }
    return build_config_tools(cfg)[0]


def test_agent_can_see_how_its_plugin_is_bound(show_config):
    """The #2540 incident: two sessions lost to a board bound to the wrong repo, with
    the answer in a file no tool could open."""
    out = show_config.invoke({"section": "project_board"})

    assert "protoLabsAI/protoAgent" in out
    assert json.loads(out)["project_board"]["repo"] == "protoLabsAI/protoAgent"


def test_dotted_selector_reads_nested_value(show_config_with_projects):
    out = show_config_with_projects.invoke({"section": "project_board.projects.proj-003"})

    assert json.loads(out)["project_board.projects.proj-003"]["repo"] == "org/repo-003"


def test_exact_top_level_section_with_dot_still_wins_over_path_parsing():
    cfg = LangGraphConfig()
    cfg.plugin_config = {
        "vendor.plugin": {"repo": "org/exact-section"},
        "vendor": {"plugin": {"repo": "org/nested-section"}},
    }
    show_config = build_config_tools(cfg)[0]

    out = show_config.invoke({"section": "vendor.plugin"})

    assert json.loads(out)["vendor.plugin"]["repo"] == "org/exact-section"


def test_dotted_selector_reports_missing_path(show_config_with_projects):
    out = show_config_with_projects.invoke({"section": "project_board.projects.missing"})

    assert out.startswith("Error: no config path 'project_board.projects.missing'")
    assert "missing 'missing' at project_board.projects" in out
    assert "proj-000" in out


def test_nested_map_can_be_reconstructed_from_deterministic_pages(show_config_with_projects):
    first = json.loads(show_config_with_projects.invoke({"section": "project_board.projects", "limit": 3}))
    second = json.loads(
        show_config_with_projects.invoke(
            {
                "section": "project_board.projects",
                "offset": first["pagination"]["next_offset"],
                "limit": 3,
            }
        )
    )
    third = json.loads(
        show_config_with_projects.invoke(
            {
                "section": "project_board.projects",
                "offset": second["pagination"]["next_offset"],
                "limit": 3,
            }
        )
    )

    assert first["pagination"] == {
        "offset": 0,
        "limit": 3,
        "returned": 3,
        "total": 7,
        "next_offset": 3,
        "has_more": True,
    }
    assert second["pagination"]["next_offset"] == 6
    assert third["pagination"] == {
        "offset": 6,
        "limit": 3,
        "returned": 1,
        "total": 7,
        "next_offset": None,
        "has_more": False,
    }
    reconstructed = {}
    reconstructed.update(first["value"])
    reconstructed.update(second["value"])
    reconstructed.update(third["value"])
    assert list(reconstructed) == [f"proj-{i:03d}" for i in range(7)]
    assert reconstructed["proj-006"]["repo"] == "org/repo-006"


def test_large_nested_map_exceeding_cap_is_readable_across_pages():
    cfg = LangGraphConfig()
    cfg.plugin_config = {
        "project_board": {
            "projects": {
                f"proj-{i:03d}": {
                    "repo": f"org/repo-{i:03d}",
                    "description": "x" * 400,
                }
                for i in range(40)
            }
        }
    }
    show_config = build_config_tools(cfg)[0]

    whole = show_config.invoke({"section": "project_board.projects"})
    assert "truncated at" not in whole
    assert json.loads(whole)["pagination"]["total"] == 40

    reconstructed = {}
    offset = 0
    while True:
        page = json.loads(show_config.invoke({"section": "project_board.projects", "offset": offset, "limit": 10}))
        reconstructed.update(page["value"])
        if page["pagination"]["next_offset"] is None:
            break
        offset = page["pagination"]["next_offset"]

    assert len(reconstructed) == 40
    assert reconstructed["proj-000"]["description"] == "x" * 400
    assert reconstructed["proj-039"]["repo"] == "org/repo-039"


def test_parent_with_one_oversized_child_points_instead_of_dead_ending():
    """Selecting a parent whose single child busts the cap must not dead-end: the child
    comes back as a drill-in pointer, the cursor still advances, and the full child stays
    readable via the deeper dotted path — no data lost, nothing silently cut."""
    cfg = LangGraphConfig()
    cfg.plugin_config = {
        "project_board": {
            "repo": "org/repo",
            "projects": {
                f"proj-{i:03d}": {
                    "repo": f"org/repo-{i:03d}",
                    "api_token": f"pbt_project_{i:03d}",
                    "blob": "y" * 500,
                }
                for i in range(60)
            },
        }
    }
    show_config = build_config_tools(cfg)[0]

    first = show_config.invoke({"section": "project_board"})
    assert "truncated at" not in first  # not the old silent-cut sentinel
    page = json.loads(first)
    # `projects` sorts before `repo`, so it is the first (oversized) child.
    pointer = page["value"]["projects"]
    assert pointer["__truncated__"] is True
    assert pointer["read_with"] == "project_board.projects"
    assert pointer["type"] == "object"
    assert pointer["keys"] == 60
    # A pointer carries shape only — never the value, so no nested secret rides along.
    assert "pbt_project_" not in first
    # The cursor advanced by one, so the sibling `repo` is still reachable.
    assert page["pagination"]["returned"] == 1
    assert page["pagination"]["has_more"] is True

    # Following the pointer reconstructs the whole child across pages, redacted throughout.
    reconstructed = {}
    offset = 0
    while True:
        child_page = json.loads(
            show_config.invoke({"section": "project_board.projects", "offset": offset, "limit": 10})
        )
        reconstructed.update(child_page["value"])
        if child_page["pagination"]["next_offset"] is None:
            break
        offset = child_page["pagination"]["next_offset"]

    assert len(reconstructed) == 60
    assert reconstructed["proj-059"]["repo"] == "org/repo-059"
    assert reconstructed["proj-000"]["api_token"] == _REDACTED


@pytest.mark.parametrize(
    "segments",
    [
        ["project_board", "projects", "proj-003"],
        ["project_board", "registry", "scope.one"],  # dot inside a key
        ["vendor.plugin", "child"],  # dot in a top-level key name
        ["a", "", "b"],  # empty-string key in the middle
        ["parent", ""],  # empty-string key at the leaf
        ["with\\slash", "x"],  # backslash inside a key
        ["dot.and\\slash", ""],  # every special char at once
    ],
)
def test_path_escaping_round_trips_any_key(segments):
    """The invariant the drill-in pointer relies on: escaping then re-splitting a segment
    list returns it verbatim, so a pointer built from resolved segments always resolves
    back to the same child — even when a key holds a dot, a backslash, or is empty."""
    assert _split_path(_join_path(segments)) == segments
    for seg in segments:
        assert _split_path(_escape_segment(seg)) == [seg]


def test_oversized_child_with_dotted_key_stays_addressable():
    """Review fix: raw dot-concatenation produced an unresolvable pointer for a child whose
    key contains a dot, so its value was silently lost. The escaped selector resolves
    straight back to that child, and the whole child reconstructs across pages."""
    child = {f"item-{i:03d}": "z" * 20 for i in range(500)}
    child["api_token"] = "pbt_secret"
    cfg = LangGraphConfig()
    cfg.plugin_config = {"project_board": {"registry": {"scope.one": child}}}
    show_config = build_config_tools(cfg)[0]

    page = json.loads(show_config.invoke({"section": "project_board.registry"}))
    pointer = page["value"]["scope.one"]
    assert pointer["__truncated__"] is True
    assert pointer["type"] == "object"
    # The dot in the key is escaped, so the deeper path targets the child itself rather
    # than splitting into project_board.registry.scope -> one.
    assert pointer["read_with"] == r"project_board.registry.scope\.one"
    assert "pbt_secret" not in json.dumps(page)  # pointer carries shape only, never value

    reconstructed = {}
    offset = 0
    while True:
        cp = json.loads(show_config.invoke({"section": pointer["read_with"], "offset": offset, "limit": 100}))
        reconstructed.update(cp["value"])
        if cp["pagination"]["next_offset"] is None:
            break
        offset = cp["pagination"]["next_offset"]

    assert len(reconstructed) == 501
    assert reconstructed["item-499"] == "z" * 20
    assert reconstructed["api_token"] == _REDACTED  # redacted at depth, through the pointer


def test_oversized_child_with_empty_key_stays_addressable():
    """Review fix: an oversized child under an empty-string key must stay pageable too. Its
    pointer resolves through a trailing empty segment instead of dead-ending."""
    child = {f"item-{i:03d}": "z" * 20 for i in range(500)}
    cfg = LangGraphConfig()
    cfg.plugin_config = {"project_board": {"registry": {"": child}}}
    show_config = build_config_tools(cfg)[0]

    page = json.loads(show_config.invoke({"section": "project_board.registry"}))
    pointer = page["value"][""]
    assert pointer["__truncated__"] is True
    assert pointer["read_with"] == "project_board.registry."

    reconstructed = {}
    offset = 0
    while True:
        cp = json.loads(show_config.invoke({"section": pointer["read_with"], "offset": offset, "limit": 100}))
        reconstructed.update(cp["value"])
        if cp["pagination"]["next_offset"] is None:
            break
        offset = cp["pagination"]["next_offset"]

    assert len(reconstructed) == 500
    assert reconstructed["item-000"] == "z" * 20


def test_dotted_key_child_reads_directly_via_escaped_selector():
    """A nested key containing a dot is reachable head-on with an escaped selector, not
    only via a drill-in pointer."""
    cfg = LangGraphConfig()
    cfg.plugin_config = {"project_board": {"registry": {"scope.one": {"repo": "org/dotted"}}}}
    show_config = build_config_tools(cfg)[0]

    out = show_config.invoke({"section": r"project_board.registry.scope\.one"})

    assert json.loads(out)[r"project_board.registry.scope\.one"]["repo"] == "org/dotted"


def test_large_selected_string_is_paged_without_truncated_json():
    large_note = "abcdefghijklmnopqrstuvwxyz" * 600
    cfg = LangGraphConfig()
    cfg.plugin_config = {
        "project_board": {
            "large_note": large_note,
        }
    }
    show_config = build_config_tools(cfg)[0]

    first = json.loads(show_config.invoke({"section": "project_board.large_note"}))

    assert first["pagination"] == {
        "offset": 0,
        "limit": 100,
        "returned": 100,
        "total": 15600,
        "next_offset": 100,
        "has_more": True,
    }

    chunks = [first["value"]]
    offset = first["pagination"]["next_offset"]
    while offset is not None:
        page = json.loads(
            show_config.invoke(
                {
                    "section": "project_board.large_note",
                    "offset": offset,
                    "limit": 500,
                }
            )
        )
        chunks.append(page["value"])
        offset = page["pagination"]["next_offset"]

    assert "".join(chunks) == large_note


def test_nested_page_redacts_secret_shaped_values(show_config_with_projects):
    out = show_config_with_projects.invoke({"section": "project_board.projects", "limit": 2})

    assert "pbt_project_" not in out
    page = json.loads(out)
    assert page["value"]["proj-000"]["api_token"] == _REDACTED
    assert page["value"]["proj-001"]["api_token"] == _REDACTED


def test_mcp_env_and_headers_never_reach_the_model(show_config):
    """`config_to_dict` emits these verbatim — correct for the token-gated operator API,
    wrong for a destination that is the model's context and the chat transcript."""
    out = show_config.invoke({"section": "mcp"})

    assert "ghp_realtoken" not in out
    assert "sk-live-abc" not in out
    servers = {s["name"]: s for s in json.loads(out)["mcp"]["servers"]}
    # Masked, not dropped — "a token IS set here" is exactly what a diagnosing agent needs.
    assert servers["gh"]["env"]["GITHUB_TOKEN"] == _REDACTED
    assert servers["gh"]["env"]["SOME_FLAG"] == _REDACTED
    assert servers["remote"]["headers"]["Authorization"] == _REDACTED
    # Non-secret wiring survives, or the tool would be useless for diagnosis.
    assert servers["gh"]["command"] == "gh-mcp"
    assert servers["remote"]["url"] == "https://mcp.example.com"


def test_no_secret_survives_anywhere_in_the_whole_document(show_config):
    """The blanket check: whatever section it sits in, a credential must not come back."""
    out = show_config.invoke({})

    for leaked in ("ghp_realtoken", "sk-live-abc", "pbt_live"):
        assert leaked not in out, leaked


def test_redaction_covers_sections_nobody_updated_this_module_for():
    """Fails closed by SHAPE, so a plugin section added later is covered without anyone
    remembering to come back here."""
    doc = redact_for_agent(
        {
            "some_future_plugin": {
                "endpoint": "https://api.example.com",
                "access_token": "tok_live_123",
                "nested": [{"client_secret": "cs_live_456"}],
                "env": {"ANYTHING": "could-be-a-token"},
            }
        }
    )

    section = doc["some_future_plugin"]
    assert section["endpoint"] == "https://api.example.com"
    assert section["access_token"] == _REDACTED
    assert section["nested"][0]["client_secret"] == _REDACTED
    assert section["env"]["ANYTHING"] == _REDACTED


def test_blank_values_are_left_alone_so_unset_still_reads_as_unset():
    """Masking a blank would say "a token is set here" when none is — the exact
    confusion this tool exists to end."""
    doc = redact_for_agent({"svc": {"api_key": "", "token": None, "env": {"EMPTY": ""}}})

    assert doc["svc"]["api_key"] == ""
    assert doc["svc"]["token"] is None
    assert doc["svc"]["env"]["EMPTY"] == ""


def test_unknown_section_suggests_instead_of_failing_blind(show_config):
    out = show_config.invoke({"section": "project_bord"})

    assert out.startswith("Error:")
    assert "project_board" in out  # near-match suggestion
    assert "Sections:" in out


def test_tool_description_tells_the_model_what_the_marker_means(show_config):
    """A masked value is only useful if the model knows a mask is what it's seeing."""
    assert _REDACTED in show_config.description
    assert "Read-only" in show_config.description


@pytest.fixture
def serving(monkeypatch):
    """Pretend a server is actually serving in THIS process: ``bound_base_url`` reads the
    bind host + port straight off ``STATE`` (never a socket). ``main_loop`` is the "a loop
    is up" signal it gates on. monkeypatch restores the singleton after the test."""
    from runtime.state import STATE

    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)

    def _bind(host, port):
        monkeypatch.setattr(STATE, "main_loop", object())
        monkeypatch.setattr(STATE, "bind_host", host)
        monkeypatch.setattr(STATE, "active_port", port)

    return _bind


@pytest.fixture
def not_serving(monkeypatch):
    """No server serving — pin ``main_loop`` to None so the "unknown port" path is
    deterministic even if another test left the process-wide singleton populated."""
    from runtime.state import STATE

    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)
    monkeypatch.setattr(STATE, "main_loop", None)
    return STATE


def test_self_url_section_reports_local_public_preferred(serving):
    serving("127.0.0.1", 7871)
    cfg = LangGraphConfig()
    cfg.public_console_url = "https://agent.example.com"
    tool = build_config_tools(cfg)[0]

    out = json.loads(tool.invoke({"section": "self_url"}))["self_url"]

    assert out["local"] == "http://127.0.0.1:7871"
    assert out["public"] == "https://agent.example.com"
    assert out["preferred"] == "https://agent.example.com"
    assert "note" not in out


def test_self_url_preferred_falls_back_to_local_without_public(serving):
    serving("127.0.0.1", 7871)
    tool = build_config_tools(LangGraphConfig())[0]  # public_console_url defaults to ""

    out = json.loads(tool.invoke({"section": "self_url"}))["self_url"]

    assert out["public"] == ""
    assert out["local"] == "http://127.0.0.1:7871"
    assert out["preferred"] == "http://127.0.0.1:7871"


def test_self_url_wildcard_bind_renders_as_loopback(serving):
    """A 0.0.0.0 / :: bind listens on loopback too, so a same-host client reaches it at
    127.0.0.1 — never report the wildcard as the address."""
    serving("0.0.0.0", 7871)
    tool = build_config_tools(LangGraphConfig())[0]

    out = json.loads(tool.invoke({"section": "self_url"}))["self_url"]

    assert out["local"] == "http://127.0.0.1:7871"
    assert out["preferred"] == "http://127.0.0.1:7871"


def test_self_url_without_running_server_is_blank_with_a_note(not_serving):
    """Tools built outside a running server can't know the bound port — report "" and say
    why, and never guess or probe."""
    cfg = LangGraphConfig()
    cfg.public_console_url = "https://agent.example.com"
    tool = build_config_tools(cfg)[0]

    out = json.loads(tool.invoke({"section": "self_url"}))["self_url"]

    assert out["local"] == ""
    assert out["note"]
    # A public URL is still known even with no local server, and is still preferred.
    assert out["public"] == "https://agent.example.com"
    assert out["preferred"] == "https://agent.example.com"


def test_self_url_without_server_or_public_is_entirely_blank(not_serving):
    tool = build_config_tools(LangGraphConfig())[0]

    out = json.loads(tool.invoke({"section": "self_url"}))["self_url"]

    assert out == {"local": "", "public": "", "preferred": "", "note": out["note"]}
    assert out["note"]


def test_self_url_appears_in_whole_config_view(not_serving):
    """It rides the whole-config view (and the section list), not only an explicit
    ``section="self_url"`` selection."""
    out = build_config_tools(LangGraphConfig())[0].invoke({})
    doc = json.loads(out)

    assert "self_url" in doc
    assert set(doc["self_url"]) >= {"local", "public", "preferred"}


def test_self_url_listed_in_section_index_when_config_too_large(not_serving):
    """When the whole config is too big to render, the fallback is a section index — and
    ``self_url`` must still be listed there as a selectable section."""
    cfg = LangGraphConfig()
    cfg.plugin_config = {"bulky": {f"k{i:03d}": "x" * 400 for i in range(100)}}
    out = build_config_tools(cfg)[0].invoke({})

    assert "too large to show at once" in out  # the section-index fallback, not full JSON
    assert "self_url" in out


def test_self_url_opens_no_socket(serving, monkeypatch):
    """The whole point is to NOT probe ports: resolving self_url must never touch a socket."""
    import socket

    def _no_sockets(*a, **k):
        raise AssertionError("show_config(self_url) must not open a socket")

    monkeypatch.setattr(socket, "socket", _no_sockets)
    serving("0.0.0.0", 7871)
    tool = build_config_tools(LangGraphConfig())[0]

    out = json.loads(tool.invoke({"section": "self_url"}))["self_url"]

    assert out["local"] == "http://127.0.0.1:7871"


def test_self_url_documented_as_the_port_probing_alternative():
    tool = build_config_tools(LangGraphConfig())[0]

    assert "self_url" in tool.description
    assert "probing ports" in tool.description


# ── version / running-build (#4876) ────────────────────────────────────────


@pytest.mark.platform_sensitive
def test_version_snapshot_precedes_first_query():
    """Boot in a fresh interpreter so test collection cannot initialize the snapshot."""
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = textwrap.dedent('''
        import json
        import subprocess
        import sys
        from datetime import datetime, timezone
        from pathlib import Path
        from unittest.mock import patch

        import infra.paths

        # Import-time subprocess calls vary by platform. Fake only build_info's
        # exact queries against this checkout; pass everything else through.
        real_run = subprocess.run
        git_calls = []
        git_prefix = ["git", "-C", str(Path.cwd())]
        sha_command = git_prefix + ["rev-parse", "--short", "HEAD"]
        status_command = git_prefix + ["status", "--porcelain"]

        def startup_git(args, *popenargs, **kwargs):
            argv = list(args) if isinstance(args, (list, tuple)) else [args]
            if argv == sha_command:
                git_calls.append(argv)
                return subprocess.CompletedProcess(args, 0, stdout="abcdef123\\n")
            if argv == status_command:
                git_calls.append(argv)
                return subprocess.CompletedProcess(args, 0, stdout="")
            return real_run(args, *popenargs, **kwargs)

        # An exactly representable monotonic anchor (#5036): with a real one, `anchor + 7200`
        # minus `anchor` can land at 7199.99…, which int() truncates to 7199. Pinning the
        # clock only while `server` imports keeps the proof that the anchor is import-time.
        IMPORT_MONOTONIC = 4096.0

        before = datetime.now(timezone.utc)
        with patch("subprocess.run", side_effect=startup_git), patch(
            "infra.paths.app_root", return_value=Path.cwd()
        ), patch("time.monotonic", return_value=IMPORT_MONOTONIC):
            # Exercise passthrough on every host, even when its imports do not
            # happen to spawn a process. A different rev-parse must stay real too.
            for command, expected in [
                ([sys.executable, "-c", "print('passthrough')"], "passthrough"),
                (git_prefix + ["rev-parse", "--is-inside-work-tree"], "true"),
            ]:
                probe = subprocess.run(
                    command, capture_output=True, text=True, timeout=10,
                )
                assert probe.returncode == 0 and probe.stdout.strip() == expected, (
                    f"passthrough {command!r} returned {probe!r}; git calls: {git_calls!r}"
                )
            assert not git_calls, f"passthrough calls were recorded as build queries: {git_calls!r}"
            import server
        after = datetime.now(timezone.utc)
        assert "infra.build_info" in sys.modules, (
            "server startup must capture build identity (infra.build_info not imported)"
        )
        from infra import build_info as bi
        assert bi._STARTED_MONOTONIC == IMPORT_MONOTONIC, (
            f"the uptime anchor must be taken at import; got {bi._STARTED_MONOTONIC!r}"
        )

        rev_parse = [c for c in git_calls if c == sha_command]
        status = [c for c in git_calls if c == status_command]
        assert len(rev_parse) == 1, (
            f"build_info must run exactly one git rev-parse at import; recorded git calls: {git_calls!r}"
        )
        assert len(status) == 1, (
            f"build_info must run exactly one git status at import; recorded git calls: {git_calls!r}"
        )

        from graph.config import LangGraphConfig
        from tools.config_tools import build_config_tools

        # A checkout changed on disk after boot must not change the running identity.
        with patch.object(bi, "_git", return_value="changed"), patch.object(
            bi.time, "monotonic", return_value=bi._STARTED_MONOTONIC + 7200
        ):
            info = json.loads(build_config_tools(LangGraphConfig())[0].invoke(
                {"section": "version"}
            ))["version"]
        assert info["uptime_s"] == 7200, (
            f"uptime_s must derive from the import-time monotonic anchor; got {info['uptime_s']!r}"
        )
        assert before <= datetime.fromisoformat(info["started_at"]) <= after, (
            f"started_at {info['started_at']!r} must fall within the server import "
            f"window {before.isoformat()}..{after.isoformat()}"
        )
        assert info["git_sha"] == "abcdef123", (
            f"git_sha must be the sha captured at import, not a later on-disk change; "
            f"got {info['git_sha']!r}"
        )
        assert info["git_dirty"] is False, (
            f"git_dirty must reflect the clean status captured at import; got {info['git_dirty']!r}"
        )
    ''')
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root / "src"), str(root)])}
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=root, env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_version_section_reports_the_running_build():
    """`section="version"` answers "which version are you on?" — the package version,
    install kind/path, process start time and a monotonic uptime, in one view."""
    from infra.paths import package_version

    out = json.loads(build_config_tools(LangGraphConfig())[0].invoke({"section": "version"}))["version"]

    # The version MUST equal the single shared resolver /healthz also reports from.
    assert out["version"] == package_version()
    assert out["install_kind"] in {"desktop", "pypi", "source"}
    assert out["install_path"]
    # ISO-8601 UTC start time + an int uptime that can't be negative.
    assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", out["started_at"])
    assert isinstance(out["uptime_s"], int) and out["uptime_s"] >= 0
    # git identity is always present as keys — concrete when on a checkout, "unknown" when not.
    assert "git_sha" in out and "git_dirty" in out


@pytest.mark.platform_sensitive
def test_version_from_source_checkout_exposes_git_sha_and_dirty(monkeypatch, tmp_path):
    """An isolated checkout reports clean and dirty states through the tool."""
    import subprocess

    from infra import build_info as bi

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()

    git("init")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    git("add", "pyproject.toml")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com",
        "-c", "commit.gpgsign=false", "commit", "-m", "test build")
    sha = git("rev-parse", "--short", "HEAD")
    monkeypatch.setattr(bi, "app_root", lambda: tmp_path)
    tool = build_config_tools(LangGraphConfig())[0]
    for dirty in (False, True):
        if dirty:
            (tmp_path / "untracked.txt").write_text("dirty", encoding="utf-8")
        monkeypatch.setattr(bi, "_STATIC_BUILD_INFO", bi._collect())
        info = json.loads(tool.invoke({"section": "version"}))["version"]
        assert info["install_kind"] == "source"
        assert info["install_path"] == str(tmp_path)
        assert info["git_sha"] == sha
        assert info["git_dirty"] is dirty


@pytest.mark.parametrize("failure", ["missing", "timeout", "exit"])
def test_version_reports_unknown_sha_when_git_is_unavailable(monkeypatch, tmp_path, failure):
    """git absent / failing must degrade to "unknown" without raising — a status field is
    never worth taking a turn down for."""
    from infra import build_info as bi
    import subprocess

    def failed_git(args, **kwargs):
        assert kwargs["timeout"] == bi._GIT_TIMEOUT_S
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        if failure == "missing":
            raise FileNotFoundError("git unavailable")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, 128, stdout="", stderr="not a repository")

    (tmp_path / "pyproject.toml").touch()
    monkeypatch.setattr(bi, "app_root", lambda: tmp_path)
    monkeypatch.setattr(bi.subprocess, "run", failed_git)
    monkeypatch.setattr(bi, "_STATIC_BUILD_INFO", bi._collect())
    info = json.loads(build_config_tools(LangGraphConfig())[0].invoke({"section": "version"}))["version"]

    assert info["git_sha"] == "unknown"
    assert info["git_dirty"] is None


@pytest.mark.platform_sensitive
def test_version_git_output_tolerates_non_utf8_diagnostics(monkeypatch, tmp_path):
    """A locale-dependent Git diagnostic must not crash build collection."""
    import subprocess
    import sys

    from infra import build_info as bi

    run = subprocess.run

    def git_with_diagnostic(args, **kwargs):
        # Use a real pipe so subprocess's decoder is exercised on every OS.
        return run(
            [sys.executable, "-c", "import os; os.write(1, b'abcdef123\\n'); os.write(2, b'\\xff')"],
            **kwargs,
        )

    monkeypatch.setattr(bi.subprocess, "run", git_with_diagnostic)
    assert bi._git(tmp_path, "rev-parse", "--short", "HEAD") == "abcdef123"


def test_version_reports_unknown_sha_for_an_installed_package_path(monkeypatch, tmp_path):
    """A wheel install under site-packages has no repo to describe: kind is "pypi" and git
    is never shelled out, so the sha is "unknown" rather than an error."""
    from infra import build_info as bi

    fake = tmp_path / "site-packages" / "protoagent"
    fake.mkdir(parents=True)
    monkeypatch.setattr(bi, "app_root", lambda: fake)

    def _no_git(*a, **k):
        raise AssertionError("an installed-package build must not shell out to git")

    monkeypatch.setattr(bi, "_git", _no_git)

    monkeypatch.setattr(bi, "_STATIC_BUILD_INFO", bi._collect())
    info = json.loads(build_config_tools(LangGraphConfig())[0].invoke({"section": "version"}))["version"]

    assert info["install_kind"] == "pypi"
    assert info["git_sha"] == "unknown"
    assert info["git_dirty"] is None
    assert info["version"] == bi.package_version()


def test_version_appears_in_whole_config_view():
    """It rides the whole-config view (and the section list), not only an explicit
    ``section="version"`` selection."""
    doc = json.loads(build_config_tools(LangGraphConfig())[0].invoke({}))

    assert "version" in doc
    assert set(doc["version"]) >= {
        "version",
        "git_sha",
        "git_dirty",
        "install_kind",
        "install_path",
        "started_at",
        "uptime_s",
    }


def test_version_listed_in_section_index_when_config_too_large():
    """When the whole config is too big to render, the fallback is a section index — and
    ``version`` must still be listed there as a selectable section."""
    cfg = LangGraphConfig()
    cfg.plugin_config = {"bulky": {f"k{i:03d}": "x" * 400 for i in range(100)}}
    out = build_config_tools(cfg)[0].invoke({})

    assert "too large to show at once" in out
    assert "version" in out


def test_version_documented_as_the_what_version_answer():
    tool = build_config_tools(LangGraphConfig())[0]

    assert 'section="version"' in tool.description
    assert "/healthz" in tool.description


def test_show_config_binds_with_the_core_toolset():
    from tools.lg_tools import get_all_tools

    names = {t.name for t in get_all_tools(graph_config=LangGraphConfig())}
    assert "show_config" in names

    # No config → nothing to introspect, and nothing to leak.
    assert "show_config" not in {t.name for t in get_all_tools()}


def test_operator_can_turn_it_off():
    """ADR 0005: the operator denylist covers it like any other core tool."""
    from tools.lg_tools import get_all_tools, set_disabled_tools

    try:
        set_disabled_tools(["show_config"])
        names = {t.name for t in get_all_tools(graph_config=LangGraphConfig())}
        assert "show_config" not in names
    finally:
        set_disabled_tools([])


@pytest.mark.parametrize(
    "value",
    [
        ["synthetic-secret"],
        [["synthetic-secret"]],
        [{"value": "synthetic-secret"}],
        {"primary": "synthetic-secret", "nested": ["synthetic-secret"]},
    ],
)
def test_sensitive_container_is_masked_without_mutating_config(value):
    import copy

    original = {"plugin": {"API_KEYS": value, "endpoint": "https://example.com"}}
    before = copy.deepcopy(original)
    redacted = redact_for_agent(original)
    assert redacted["plugin"]["API_KEYS"] == _REDACTED
    assert "synthetic-secret" not in json.dumps(redacted)
    assert redacted["plugin"]["endpoint"] == "https://example.com"
    assert original == before


@pytest.mark.parametrize("empty", [None, "", [], {}])
def test_unset_sensitive_containers_remain_unset(empty):
    assert redact_for_agent({"credentials": empty}) == {"credentials": empty}


def test_show_config_masks_secret_containers_before_selection_and_pagination():
    cfg = LangGraphConfig()
    cfg.plugin_config = {
        "future_plugin": {
            "api_keys": ["synthetic-secret"],
            "credentials": {"primary": "synthetic-secret"},
            "endpoint": "https://example.com",
        }
    }
    tool = build_config_tools(cfg)[0]
    for args in (
        {},
        {"section": "future_plugin"},
        {"section": "future_plugin", "limit": 1},
        {"section": "future_plugin.api_keys"},
        {"section": "future_plugin.api_keys.0"},
        {"section": "future_plugin.credentials.primary"},
    ):
        result = tool.invoke(args)
        assert "synthetic-secret" not in result
    assert json.loads(tool.invoke({"section": "future_plugin.api_keys"})) == {"future_plugin.api_keys": _REDACTED}


# --- #5523: a SET secret reads «redacted», an unset one reads "" ---------------------


def _plugin_schemas(monkeypatch, *, section="careercoach", secrets=("api_key",), fail=False):
    """Stand in for installed-plugin schema discovery — the seam both ``config_to_dict``
    and ``show_config`` read plugin-declared secrets through."""
    from graph.plugins import pconfig

    def discover(*, strict=False):
        if fail:
            raise RuntimeError("plugin discovery is down")
        return [pconfig.PluginConfigSchema(plugin_id=section, section=section, secrets=list(secrets))]

    monkeypatch.setattr(pconfig, "installed_plugin_config_schemas", discover)


def test_set_plugin_secret_reads_redacted_not_blank(monkeypatch):
    """The jobCoach incident: a correctly saved plugin secret read "" and looked missing."""
    _plugin_schemas(monkeypatch)
    cfg = LangGraphConfig()
    cfg.plugin_config = {"careercoach": {"api_key": "SEEKRIT", "region": "us"}}
    show = build_config_tools(cfg)[0]

    out = show.invoke({"section": "careercoach.api_key"})
    assert json.loads(out) == {"careercoach.api_key": _REDACTED}
    assert "SEEKRIT" not in out

    whole = show.invoke({"section": "careercoach"})
    assert json.loads(whole)["careercoach"] == {"api_key": _REDACTED, "region": "us"}
    assert "SEEKRIT" not in show.invoke({})
    assert cfg.plugin_config["careercoach"]["api_key"] == "SEEKRIT"  # live config untouched


def test_set_plugin_secret_with_an_innocuous_name_reads_redacted(monkeypatch):
    """The schema, not the key name, says what is secret: nothing in "passphrase"
    matches the name hints, so only the declared-secret pass can mark it."""
    _plugin_schemas(monkeypatch, secrets=("passphrase",))
    cfg = LangGraphConfig()
    cfg.plugin_config = {"careercoach": {"passphrase": "SEEKRIT"}}

    out = build_config_tools(cfg)[0].invoke({"section": "careercoach.passphrase"})

    assert json.loads(out) == {"careercoach.passphrase": _REDACTED}
    assert "SEEKRIT" not in out


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_plugin_secret_still_reads_unset(monkeypatch, blank):
    _plugin_schemas(monkeypatch)
    cfg = LangGraphConfig()
    cfg.plugin_config = {"careercoach": {"api_key": blank}}

    out = build_config_tools(cfg)[0].invoke({"section": "careercoach.api_key"})

    assert json.loads(out) == {"careercoach.api_key": ""}


def test_set_core_secret_reads_redacted_and_unset_reads_blank():
    cfg = LangGraphConfig()
    cfg.api_key = ""
    show = build_config_tools(cfg)[0]
    assert json.loads(show.invoke({"section": "model.api_key"})) == {"model.api_key": ""}

    cfg.api_key = "sk-SEEKRIT"
    out = show.invoke({"section": "model.api_key"})
    assert json.loads(out) == {"model.api_key": _REDACTED}
    assert "SEEKRIT" not in out
    assert "SEEKRIT" not in show.invoke({"section": "model"})


def test_every_core_secret_field_is_marked_when_set():
    """Each set core secret resolves to the marker — at its own slot, or at an ancestor
    the name-based pass already masked whole (``secrets_manager``)."""
    from graph.config_io import config_to_dict
    from graph.settings_schema import FIELDS
    from tools.config_tools import _mark_set_secrets

    secret_fields = [f for f in FIELDS if f.type == "secret"]
    assert secret_fields
    cfg = LangGraphConfig()
    for i, f in enumerate(secret_fields):
        setattr(cfg, f.attr, f"SEEKRIT-{i}")

    doc = redact_for_agent(config_to_dict(cfg))
    _mark_set_secrets(doc, cfg)

    for f in secret_fields:
        cursor = doc
        for part in f.key.split("."):
            if cursor == _REDACTED:
                break
            cursor = cursor[part]
        assert cursor == _REDACTED, f.key
    assert "SEEKRIT" not in json.dumps(doc)


def test_plugin_values_never_leak_when_schema_discovery_fails(monkeypatch):
    """Fail safe: with no schema a secret can't be told from a setting, so every set
    value reads as the marker and a blank one still reads as blank."""
    _plugin_schemas(monkeypatch, fail=True)
    cfg = LangGraphConfig()
    cfg.plugin_config = {"careercoach": {"api_key": "SEEKRIT", "passphrase": "SEEKRIT-2", "unset": ""}}
    show = build_config_tools(cfg)[0]

    out = show.invoke({"section": "careercoach"})

    assert json.loads(out)["careercoach"] == {"api_key": _REDACTED, "passphrase": _REDACTED, "unset": ""}
    assert "SEEKRIT" not in out
    assert "SEEKRIT" not in show.invoke({})


# ── model.effective: which model serves this conversation (#5985) ─────────────


def _effective(state):
    cfg = LangGraphConfig(model_name="default-model")
    # What ToolNode does: the state goes in beside the model's own arguments.
    out = build_config_tools(cfg)[0].invoke({"section": "model.effective", "state": state})
    return json.loads(out)["model.effective"]


def test_effective_model_reports_the_chats_override_not_the_default():
    from langchain_core.messages import AIMessage

    reply = AIMessage(content="", response_metadata={"model_name": "qwen-4"})
    got = _effective({"model": "protolabs/smart", "reasoning_effort": "high", "messages": [reply]})
    assert got == {
        "default": "default-model",
        "thread_override": "protolabs/smart",
        "reasoning_effort": "high",
        "serving": "protolabs/smart",
        "provider_reported": "qwen-4",
    }


def test_effective_model_without_an_override_is_the_default():
    got = _effective({"model": "", "messages": []})
    assert got["thread_override"] is None and got["serving"] == got["default"] == "default-model"


def test_effective_model_names_the_first_model_of_a_chain():
    out = build_config_tools(LangGraphConfig(model_name=["first", "second"]))[0].invoke({"section": "model.effective"})
    got = json.loads(out)["model.effective"]
    assert got["default"] == got["serving"] == "first"


def test_effective_model_when_an_inherited_pick_fell_back():
    from graph.subagent_model import inherited_pick_scope

    with inherited_pick_scope("picked") as pick:
        assert _effective({"model": "picked"})["serving"] == "picked"
        pick.fell_back = True
        assert _effective({"model": "picked"})["serving"] == "default-model"


def test_effective_model_in_a_subagent_does_not_claim_the_default():
    got = _effective({"subagent_fence": ["x"]})
    assert got["serving"] is None and "subagent" in got["note"]


def test_injected_state_is_not_an_argument_the_model_sees():
    tool = build_config_tools(LangGraphConfig())[0]
    assert set(tool.tool_call_schema.model_json_schema()["properties"]) == {"section", "offset", "limit"}
