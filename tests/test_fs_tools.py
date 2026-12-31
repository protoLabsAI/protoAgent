"""Tests for the fenced multi-project filesystem toolset (ADR 0007)."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
from pathlib import Path
from dataclasses import dataclass, field

import pytest

from tools.fs_tools import Project, ProjectRegistry, build_fs_tools

pytestmark = pytest.mark.platform_sensitive

_LIST_COMMAND = "dir /b" if os.name == "nt" else "ls"

_HAS_RG = shutil.which("rg") is not None
_HAS_GIT = shutil.which("git") is not None


@dataclass
class _Cfg:
    filesystem_enabled: bool = True
    filesystem_allow_run: bool = False
    filesystem_run_requires_approval: bool = True
    filesystem_bypass_allowed: bool = True
    filesystem_write_requires_approval: bool = False
    filesystem_delete_requires_approval: bool = True
    filesystem_projects: list = field(default_factory=list)
    tools_memoize_reads_enabled: bool = False
    filesystem_run_command_env_passthrough: list = field(default_factory=list)
    filesystem_compact_command_output: bool = True
    filesystem_compact_command_output_threshold: int = 8000


@pytest.fixture
def workspace(tmp_path):
    a = tmp_path / "projA"
    (a / "src").mkdir(parents=True)
    (a / "src" / "main.py").write_text("print('hello')\nTODO: fix\n")
    (a / "README.md").write_text("# A")
    b = tmp_path / "projB"
    b.mkdir()
    (b / "notes.txt").write_text("read only")
    return tmp_path, a, b


# ── registry / fence ──────────────────────────────────────────────────────────


def test_registry_resolves_within_root(workspace):
    _, a, _ = workspace
    reg = ProjectRegistry([Project("a", a, write=True)])
    assert reg.resolve("a", "src/main.py") == a / "src" / "main.py"
    assert reg.resolve("a", ".") == a


def test_registry_rejects_escape(workspace):
    _, a, _ = workspace
    reg = ProjectRegistry([Project("a", a)])
    for bad in ["../etc/passwd", "../../x", "/etc/passwd", "~/secrets"]:
        with pytest.raises(ValueError):
            reg.resolve("a", bad)


def test_registry_unknown_project(workspace):
    _, a, _ = workspace
    reg = ProjectRegistry([Project("a", a)])
    with pytest.raises(ValueError, match="unknown project"):
        reg.resolve("nope", ".")


# ── build_fs_tools wiring ──────────────────────────────────────────────────────


def _tools(cfg):
    return {t.name: t for t in build_fs_tools(cfg)}


def test_no_tools_without_valid_projects():
    assert build_fs_tools(_Cfg(filesystem_projects=[])) == []
    # No entry with both a name and a path → nothing could ever resolve → no tools.
    assert build_fs_tools(_Cfg(filesystem_projects=[{"name": "x"}])) == []


def test_all_folders_missing_warns_with_paths_but_stays_bound(caplog):
    """Configured-but-all-missing used to unbind every fs tool for the session (#2251),
    and nothing re-bound them when the folder came back (#3643). The tools now stay bound
    (each call says the folder is missing); the operator mistake still logs at WARNING
    and names the folder."""
    with caplog.at_level(logging.WARNING, logger="protoagent.fs"):
        tools = build_fs_tools(_Cfg(filesystem_projects=[{"name": "x", "path": "/nope/zzz"}]))
    assert "read_file" in {t.name for t in tools}
    msgs = [r.getMessage() for r in caplog.records]
    # The log names the RESOLVED path — `D:\\nope\\zzz` on Windows, `/nope/zzz` elsewhere.
    shown = str(Path("/nope/zzz").resolve())
    assert any("'x'" in m and shown in m for m in msgs), msgs


def test_junk_only_config_warns_not_bound(caplog):
    """An entry with no path can never come back — that one still unbinds, loudly."""
    with caplog.at_level(logging.WARNING, logger="protoagent.fs"):
        assert build_fs_tools(_Cfg(filesystem_projects=[{"name": "x"}])) == []
    assert any("NOT bound" in r.getMessage() for r in caplog.records)


def test_read_list_find_search(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    assert "hello" in t["read_file"].invoke({"project": "a", "path": "src/main.py"})
    assert "README.md" in t["list_dir"].invoke({"project": "a", "path": "."})
    assert "src/main.py" in t["find_files"].invoke({"project": "a", "pattern": "**/*.py"})
    hit = t["search_files"].invoke({"project": "a", "query": "TODO"})
    assert "main.py" in hit and "TODO" in hit


# ── search hygiene: binary + generated trees (#2541) ──────────────────────────
@pytest.fixture
def noisy_workspace(tmp_path):
    """A project whose answer is in source, surrounded by the artifacts that used to
    drown it: real marshalled bytecode, a pytest cache, and a vendored tree."""
    root = tmp_path / "noisy"
    (root / "src").mkdir(parents=True)
    (root / "src" / "store.py").write_text("SESSION_KEY = 'needle'\n")

    # A .pyc holds NUL bytes and a copy of every string literal in its source — which
    # is why it matched, and why the match was unreadable.
    (root / "src" / "__pycache__").mkdir()
    (root / "src" / "__pycache__" / "store.cpython-311.pyc").write_bytes(
        b"\xcb\r\r\n\x00\x00\x00\x00" + b"needle" + b"\x00\xe3\x00\x00"
    )
    (root / ".pytest_cache" / "v" / "cache").mkdir(parents=True)
    (root / ".pytest_cache" / "v" / "cache" / "nodeids").write_text('["test_needle"]')
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("// needle\n")
    return root


def test_search_skips_bytecode_and_generated_dirs(noisy_workspace):
    """The #2541 report: one search dumped several KB of bytecode into the model's
    context, and the cache hits duplicated (or stale-quoted) the source hit."""
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(noisy_workspace)}]))

    hit = t["search_files"].invoke({"project": "n", "query": "needle"})

    assert "src/store.py" in hit
    assert ".pyc" not in hit
    assert "__pycache__" not in hit
    assert ".pytest_cache" not in hit
    assert "node_modules" not in hit


def test_search_can_opt_back_into_generated_trees(noisy_workspace):
    """The escape hatch — grepping a vendored dependency is a real need."""
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(noisy_workspace)}]))

    hit = t["search_files"].invoke({"project": "n", "query": "needle", "include_generated": True})

    assert "node_modules/pkg/index.js" in hit


def test_no_match_says_what_was_not_searched(noisy_workspace):
    """'(no matches)' must not read as 'not in this repo' when the tool pruned trees."""
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(noisy_workspace)}]))

    out = t["search_files"].invoke({"project": "n", "query": "zzz-absent"})

    assert "no matches" in out and "include_generated" in out


_CAN_CHMOD_DENY = os.name != "nt" and getattr(os, "geteuid", lambda: 0)() != 0


@pytest.fixture
def unreadable_workspace(tmp_path):
    """A readable hit next to a chmod-000 subdirectory and a chmod-000 file. Permissions
    are restored in teardown so pytest can clean the tree up."""
    root = tmp_path / "locked"
    (root / "src").mkdir(parents=True)
    (root / "src" / "ok.py").write_text("x = 'needle'\n")
    secret = root / "secret"
    secret.mkdir()
    (secret / "inner.py").write_text("y = 'needle'\n")
    locked_file = root / "src" / "locked.py"
    locked_file.write_text("z = 'needle'\n")
    secret.chmod(0)
    locked_file.chmod(0)
    try:
        yield root
    finally:
        secret.chmod(0o755)
        locked_file.chmod(0o644)


@pytest.mark.skipif(not _CAN_CHMOD_DENY, reason="chmod 000 doesn't deny access on Windows or as root")
@pytest.mark.parametrize("include_generated", [False, True])
def test_search_skips_unreadable_paths_and_says_so(unreadable_workspace, include_generated):
    """An unreadable subdirectory used to crash the whole call on the include_generated
    path (rglob outside the try) and was silently dropped on the default one — now both
    skip it, keep the readable hits, and note the skip exactly once."""
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(unreadable_workspace)}]))

    out = t["search_files"].invoke({"project": "n", "query": "needle", "include_generated": include_generated})

    lines = out.splitlines()
    assert lines[0] == "src/ok.py:1: x = 'needle'"
    assert "secret" not in out and "locked.py" not in out
    assert lines[-1] == "(skipped 2 unreadable paths)"
    assert out.count("unreadable") == 1


@pytest.mark.skipif(not _CAN_CHMOD_DENY, reason="chmod 000 doesn't deny access on Windows or as root")
@pytest.mark.parametrize("include_generated", [False, True])
def test_no_match_still_notes_unreadable_paths(unreadable_workspace, include_generated):
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(unreadable_workspace)}]))

    out = t["search_files"].invoke({"project": "n", "query": "zzz-absent", "include_generated": include_generated})

    assert out.startswith("(no matches")
    assert out.endswith("(skipped 2 unreadable paths)")


def test_search_output_has_no_note_when_everything_was_readable(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    for include_generated in (False, True):
        out = t["search_files"].invoke({"project": "a", "query": "TODO", "include_generated": include_generated})
        assert out == "src/main.py:2: TODO: fix"


def test_search_lists_its_exclusions_in_the_tool_description(workspace):
    """Acceptance criterion: the model has to be told what it is not being shown."""
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    desc = t["search_files"].description
    assert "__pycache__" in desc and "node_modules" in desc and "include_generated" in desc


# ── search_files: ripgrep fast path + .gitignore pruning (#5097) ──────────────
@pytest.fixture
def turbo_workspace(tmp_path):
    """The pnpm/turbo shape from #5097: a source hit beside a gitignored build cache
    (``bigcache/``, the stand-in for the 8.3 GB ``.turbo/cache``) plus two `_SKIP_DIRS`
    generated-cache dirs (``.turbo``, ``storybook-static``). Every file holds 'needle'."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "ok.py").write_text("a = 'needle'\n")
    (root / "bigcache").mkdir()
    (root / "bigcache" / "junk.py").write_text("b = 'needle'\n")
    (root / ".turbo" / "cache").mkdir(parents=True)
    (root / ".turbo" / "cache" / "x.py").write_text("c = 'needle'\n")
    (root / "storybook-static").mkdir()
    (root / "storybook-static" / "y.py").write_text("d = 'needle'\n")
    (root / ".gitignore").write_text("bigcache/\n")
    return root


@pytest.mark.skipif(not (_HAS_RG and _HAS_GIT), reason="needs ripgrep and git on PATH")
def test_search_rg_does_not_descend_into_a_gitignored_cache(turbo_workspace):
    """r1 — with rg available, a whole-repo literal search does NOT descend into a
    gitignored cache dir, and returns hits in the same `file:line` format as before."""
    subprocess.run(["git", "init", "-q", str(turbo_workspace)], check=True)
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(turbo_workspace)}]))

    out = t["search_files"].invoke({"project": "n", "query": "needle"})

    assert "src/ok.py:1: a = 'needle'" in out.splitlines()  # unchanged file:line format
    assert "bigcache" not in out  # gitignored → rg never descended into it
    assert ".turbo" not in out  # _SKIP_DIRS exclude glob
    assert "storybook-static" not in out


@pytest.mark.skipif(not _HAS_RG, reason="needs ripgrep on PATH to prove the fallback is deliberate")
def test_search_without_rg_falls_back_to_python_walk_and_prunes_new_skips(turbo_workspace, monkeypatch):
    """r2 — with rg unreachable (PATH patched to an empty dir), the Python walk runs and
    still prunes the newly added `.turbo` and `storybook-static`."""
    monkeypatch.setenv("PATH", str(turbo_workspace / "no-such-bin"))
    assert shutil.which("rg") is None  # the patch really removed rg from PATH
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(turbo_workspace)}]))

    out = t["search_files"].invoke({"project": "n", "query": "needle"})

    assert "src/ok.py:1: a = 'needle'" in out.splitlines()
    assert ".turbo" not in out
    assert "storybook-static" not in out


def test_search_include_generated_reaches_ignored_and_skipped_dirs(turbo_workspace):
    """r3 — include_generated=true searches everything (the unpruned Python walk, no
    .gitignore reading), so hits in both the gitignored and the `_SKIP_DIRS` trees show."""
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(turbo_workspace)}]))

    out = t["search_files"].invoke({"project": "n", "query": "needle", "include_generated": True})

    assert "src/ok.py" in out
    assert "bigcache/junk.py" in out  # gitignored, but include_generated ignores .gitignore
    assert ".turbo/cache/x.py" in out  # a _SKIP_DIRS tree, reached when opted back in
    assert "storybook-static/y.py" in out


@pytest.mark.skipif(not _HAS_RG, reason="needs ripgrep on PATH")
def test_search_rg_keeps_a_lone_cr_as_content(tmp_path):
    """The rg path decodes bytes and splits on bare ``\\n`` (not Python universal newlines),
    so an old-Mac lone ``\\r`` of real content survives in a context line instead of splitting
    the record — matching the Python walk's ``split_lines`` (#2586)."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "mac.txt").write_bytes(b"alpha\rbeta\nNEEDLE\n")  # line 1 holds a lone \r
    t = _tools(_Cfg(filesystem_projects=[{"name": "r", "path": str(root)}]))

    out = t["search_files"].invoke({"project": "r", "query": "NEEDLE", "context_lines": 1})

    assert "mac.txt-1- alpha\rbeta" in out  # lone \r kept, record NOT split
    assert "mac.txt:2: NEEDLE" in out.splitlines()


def test_search_description_names_the_new_skip_dirs(turbo_workspace):
    """r4 — the skipped-directories disclosure (the tool description) names the new entries."""
    t = _tools(_Cfg(filesystem_projects=[{"name": "n", "path": str(turbo_workspace)}]))

    desc = t["search_files"].description
    assert ".turbo" in desc and "storybook-static" in desc


# ── search_files: regex + context lines ─────────────────────────────────────


def test_search_files_literal_by_default_regex_metachars_are_not_special(workspace):
    _, a, _ = workspace
    (a / "dotted.py").write_text("a.b = 1\naxb = 2\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "a.b"})

    assert "dotted.py:1:" in out
    assert "dotted.py:2:" not in out  # "." is a literal dot, not "any char" — axb doesn't match


def test_search_files_regex_true_matches_a_pattern(workspace):
    _, a, _ = workspace
    (a / "handlers.py").write_text("def foo_handler():\n    pass\n\ndef bar():\n    pass\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": r"def \w+_handler\(", "regex": True})

    assert "handlers.py:1:" in out
    assert "bar" not in out


def test_search_files_bad_regex_is_a_clean_error(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "(unclosed", "regex": True})

    assert out.startswith("Error:") and "regex" in out


def test_search_files_context_lines_includes_surrounding_lines(workspace):
    _, a, _ = workspace
    body = "\n".join([f"line {i}" for i in range(1, 11)]) + "\n"
    body = body.replace("line 5", "TARGET")
    (a / "ctx.py").write_text(body)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "TARGET", "context_lines": 2})

    assert "ctx.py:5: TARGET" in out  # the match line, ":" marker
    assert "ctx.py-3- line 3" in out  # context lines, "-" marker
    assert "ctx.py-4- line 4" in out
    assert "ctx.py-6- line 6" in out
    assert "ctx.py-7- line 7" in out
    assert "line 1" not in out  # outside the window
    assert "line 9" not in out


def test_search_files_context_lines_merges_overlapping_windows(workspace):
    # Two matches 3 lines apart with context=2 overlap — must render as ONE
    # block, not duplicate the lines they share.
    _, a, _ = workspace
    lines = [f"line {i}" for i in range(1, 21)]
    lines[4] = "TARGET_A"  # line 5
    lines[7] = "TARGET_B"  # line 8
    (a / "overlap.py").write_text("\n".join(lines) + "\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "TARGET", "regex": True, "context_lines": 2})

    assert out.count("line 6") == 1  # shared by both windows — not duplicated
    assert out.count("line 7") == 1
    assert "--" not in out  # adjacent/overlapping ⇒ one merged block, no separator


def test_search_files_context_lines_separates_non_adjacent_blocks(workspace):
    _, a, _ = workspace
    lines = [f"line {i}" for i in range(1, 31)]
    lines[2] = "TARGET_A"  # line 3
    lines[27] = "TARGET_B"  # line 28
    (a / "apart.py").write_text("\n".join(lines) + "\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "TARGET", "regex": True, "context_lines": 1})

    assert "--" in out  # far apart ⇒ two separate blocks


def test_search_files_context_lines_is_clamped(workspace):
    from tools.fs_tools import _MAX_CONTEXT_LINES

    _, a, _ = workspace
    lines = [f"line {i}" for i in range(1, 51)]
    lines[24] = "TARGET"  # line 25
    (a / "clamp.py").write_text("\n".join(lines) + "\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "TARGET", "context_lines": 9999})

    # Clamped to _MAX_CONTEXT_LINES either side, not the whole 49-line file.
    assert out.count("\n") + 1 <= 2 * _MAX_CONTEXT_LINES + 2


def test_search_files_context_lines_total_output_is_bounded_not_just_match_count(workspace):
    # _MAX_MATCHES bounds the number of MATCHES, not the total rendered size — at
    # a wide context_lines, many sparse matches would otherwise emit far more
    # output than the old (zero-context) tool ever could. A separate output-line
    # budget has to catch this even though the match count alone stays legal.
    from tools.fs_tools import _MAX_CONTEXT_LINES, _MAX_MATCHES, _MAX_SEARCH_OUTPUT_LINES

    _, a, _ = workspace
    # Sparse matches spaced further apart than 2*context_lines so their windows
    # never merge — each of the (well under _MAX_MATCHES) matches gets its own
    # full-width context block.
    spacing = 2 * _MAX_CONTEXT_LINES + 5
    n = 30
    assert n < _MAX_MATCHES  # the match cap must NOT be what stops this
    lines = [f"line {i}" for i in range(n * spacing)]
    for k in range(n):
        lines[k * spacing] = "TARGET"
    (a / "sparse.py").write_text("\n".join(lines) + "\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "TARGET", "context_lines": _MAX_CONTEXT_LINES})

    assert "more matches" in out  # the output cap DID engage
    rendered = out.count("\n") + 1
    assert rendered <= _MAX_SEARCH_OUTPUT_LINES + 2  # +1 for the cutoff note, +1 slack


def test_search_files_output_cap_engages_mid_range_not_just_between_matches(workspace):
    # A single run of adjacent matches merges into ONE range — the cap must still
    # cut it off mid-range, not render the whole (possibly huge) merged block
    # before ever checking.
    from tools.fs_tools import _MAX_SEARCH_OUTPUT_LINES

    _, a, _ = workspace
    n = _MAX_SEARCH_OUTPUT_LINES + 100
    lines = ["TARGET"] * n  # every line matches — one giant merged range
    (a / "dense.py").write_text("\n".join(lines) + "\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    out = t["search_files"].invoke({"project": "a", "query": "TARGET", "context_lines": 1})

    assert "more matches" in out
    assert out.count("\n") + 1 <= _MAX_SEARCH_OUTPUT_LINES + 2


def test_search_files_regex_a_pathological_pattern_times_out_cleanly(workspace, monkeypatch):
    # `query` is model-supplied; stdlib `re` has no match timeout, and capping the
    # matched slice's LENGTH does not help — verified separately that ~30-40
    # adversarial chars already take 70s+ against stdlib `re`, far below any sane
    # length cap. `regex`'s `timeout=` is the actual bound. This must return the
    # clean timeout error within a few seconds, not hang indefinitely.
    import time

    import tools.fs_tools as fs_mod

    # The production 2s bound is read per match; shrink it so the test doesn't wait it out.
    monkeypatch.setattr(fs_mod, "_REGEX_MATCH_TIMEOUT_S", 0.1)
    _, a, _ = workspace
    # (a|a)+b: confirmed empirically to blow past a 2s regex timeout at ~40 chars
    # of non-matching input — a genuinely pathological case, not a fast/optimized one.
    (a / "evil.txt").write_text("a" * 40)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))

    start = time.monotonic()
    out = t["search_files"].invoke({"project": "a", "query": r"(a|a)+b", "regex": True})
    elapsed = time.monotonic() - start

    assert elapsed < 10.0  # bounded by the per-match timeout, not left to run forever
    assert out.startswith("Error:") and "too long" in out


def test_read_file_pages_past_a_line_limit(workspace):
    # A file with more lines than the default limit used to be permanently capped
    # at the first chunk — no way to see the rest in any call. offset/limit page
    # through it, line-addressed the same way search_files reports hits.
    _, a, _ = workspace
    lines = [f"line {i}\n" for i in range(1, 251)]
    # write_bytes with an explicit LF payload — write_text applies platform newline
    # translation (CRLF on Windows), which would corrupt the exact-content asserts
    # below the same way _write_exact avoids it elsewhere in this file.
    (a / "big.txt").write_bytes("".join(lines).encode("utf-8"))
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    first = t["read_file"].invoke({"project": "a", "path": "big.txt", "limit": 100})
    assert first.startswith("line 1\n")
    assert "line 100\n" in first
    assert "line 101" not in first
    assert "showing lines 1-100 of 250; call again with offset=101" in first

    second = t["read_file"].invoke({"project": "a", "path": "big.txt", "offset": 101, "limit": 100})
    assert second.startswith("line 101\n")
    assert "showing lines 101-200 of 250; call again with offset=201" in second

    third = t["read_file"].invoke({"project": "a", "path": "big.txt", "offset": 201, "limit": 100})
    assert third.startswith("".join(lines[200:]))  # the remainder
    assert "showing lines 201-250 of 250)" in third  # still oriented — no "call again", it's EOF
    assert "call again" not in third


def test_read_file_no_limit_returns_a_small_file_whole_regardless_of_line_count(workspace):
    # Regression: _DEFAULT_READ_LINES (1000) must not become a NEW truncation
    # point for a file that's objectively small in chars but has many short
    # lines — the old char-only contract returned a file like this whole in one
    # call (well under _MAX_READ_CHARS), and an unset `limit` must still honor
    # that, not silently cap at 1000 lines just because line count > line default.
    from tools.fs_tools import _MAX_READ_CHARS

    _, a, _ = workspace
    n = 2000  # > _DEFAULT_READ_LINES, but tiny in total chars
    lines = [f"{i}\n" for i in range(n)]
    body = "".join(lines).encode("utf-8")
    assert len(body) < _MAX_READ_CHARS  # sanity: genuinely small, this isn't cheating the cap
    (a / "many_short_lines.txt").write_bytes(body)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    out = t["read_file"].invoke({"project": "a", "path": "many_short_lines.txt"})

    assert out == body.decode("utf-8")  # the WHOLE file, no truncation note, no "call again"


def test_read_file_explicit_limit_still_caps_a_file_that_would_otherwise_fit_whole(workspace):
    # The auto-extension above only kicks in when `limit` is UNSET — an explicit
    # limit is a deliberate request and must be honored exactly, even though the
    # whole file would easily fit in one call.
    _, a, _ = workspace
    lines = [f"{i}\n" for i in range(50)]  # tiny — trivially fits in one call
    (a / "small.txt").write_bytes("".join(lines).encode("utf-8"))
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    out = t["read_file"].invoke({"project": "a", "path": "small.txt", "limit": 10})

    assert out.startswith("0\n1\n")
    assert "10\n" not in out  # stopped at line 10 (0-indexed content, 10 lines: 0..9)
    assert "showing lines 1-10 of 50; call again with offset=11" in out


def test_read_file_composes_with_search_files_line_numbers(workspace):
    # The actual point of the redesign: a search_files hit's line number reads
    # straight into read_file's offset/limit — no char-offset guessing.
    _, a, _ = workspace
    lines = [f"line {i}\n" for i in range(1, 51)]
    lines[29] = "TARGET\n"  # line 30 (1-indexed)
    (a / "mid.txt").write_bytes("".join(lines).encode("utf-8"))  # see LF-payload note above
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    hit = t["search_files"].invoke({"project": "a", "query": "TARGET"})
    assert "mid.txt:30:" in hit

    around = t["read_file"].invoke({"project": "a", "path": "mid.txt", "offset": 25, "limit": 10})
    assert "TARGET\n" in around
    assert around.startswith("line 25\n")


def test_read_file_a_single_line_over_the_char_cap_is_cut_short(workspace):
    from tools.fs_tools import _MAX_READ_CHARS

    _, a, _ = workspace
    (a / "minified.js").write_text("x" * (_MAX_READ_CHARS + 100))
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    out = t["read_file"].invoke({"project": "a", "path": "minified.js"})
    assert out.startswith("x" * 100)
    assert "longer than" in out and "search_files instead" in out


def test_read_file_offset_past_the_end_is_an_error(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    out = t["read_file"].invoke({"project": "a", "path": "README.md", "offset": 10_000})
    assert out.startswith("Error:") and "past the end" in out and "lines" in out


def test_read_file_offset_1_is_valid_on_an_empty_file(workspace):
    _, a, _ = workspace
    (a / "empty.txt").write_bytes(b"")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    assert t["read_file"].invoke({"project": "a", "path": "empty.txt"}) == ""


def test_read_file_offset_past_an_empty_file_is_still_an_error(workspace):
    # total=0 must not silently bypass the past-the-end guard — only offset=1
    # (the empty-file floor) is valid; anything past it still errors.
    _, a, _ = workspace
    (a / "empty.txt").write_bytes(b"")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    out = t["read_file"].invoke({"project": "a", "path": "empty.txt", "offset": 2})
    assert out.startswith("Error:") and "past the end" in out and "(0 lines)" in out


def test_read_file_line_truncated_still_names_the_next_offset_when_more_remains(workspace):
    # A single oversized line gets cut short, but if the FILE isn't done, the
    # caller still needs a way to discover the rest.
    from tools.fs_tools import _MAX_READ_CHARS

    _, a, _ = workspace
    body = ("x" * (_MAX_READ_CHARS + 100) + "\n" + "line 2\n").encode("utf-8")
    (a / "mixed.txt").write_bytes(body)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    out = t["read_file"].invoke({"project": "a", "path": "mixed.txt"})
    assert "longer than" in out
    assert "call again with offset=2" in out  # the file isn't done — line 2 is still there

    rest = t["read_file"].invoke({"project": "a", "path": "mixed.txt", "offset": 2})
    assert rest.startswith("line 2\n")


def test_read_file_default_offset_is_unaffected_by_the_new_param(workspace):
    # A small file's default (no offset/limit) call is byte-for-byte identical to
    # before — no truncation note, no behavior change for the common case.
    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    assert t["read_file"].invoke({"project": "a", "path": p}) == _EXACT_CONTENT


def test_read_file_escape_is_refused(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = t["read_file"].invoke({"project": "a", "path": "../projB/notes.txt"})
    assert out.startswith("Error:") and "escape" in out


def test_write_and_edit_in_rw_project(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    assert "Created" in t["write_file"].invoke({"project": "a", "path": "new.txt", "content": "v1"})
    assert (a / "new.txt").read_text() == "v1"
    assert "Edited" in t["edit_file"].invoke({"project": "a", "path": "new.txt", "old": "v1", "new": "v2"})
    assert (a / "new.txt").read_text() == "v2"


def test_write_blocked_in_readonly_project(workspace):
    _, _, b = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "b", "path": str(b), "write": False}]))
    out = t["write_file"].invoke({"project": "b", "path": "x.txt", "content": "nope"})
    assert out.startswith("Error:") and "read-only" in out
    assert not (b / "x.txt").exists()


def test_edit_requires_unique_old(workspace):
    _, a, _ = workspace
    (a / "dup.txt").write_text("x\nx\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    out = t["edit_file"].invoke({"project": "a", "path": "dup.txt", "old": "x", "new": "y"})
    assert out.startswith("Error:") and "not unique" in out


# ── run_command gating ─────────────────────────────────────────────────────────


def test_run_command_absent_unless_allowed(workspace):
    _, a, _ = workspace
    base = {"name": "a", "path": str(a), "write": True}
    assert "run_command" not in _tools(_Cfg(filesystem_projects=[base], filesystem_allow_run=False))
    assert "run_command" in _tools(_Cfg(filesystem_projects=[base], filesystem_allow_run=True))


def test_run_command_executes_in_project_cwd(workspace):
    _, a, _ = workspace
    # Approval off here so the unit test exercises execution directly (the gate
    # calls interrupt(), which needs a graph runtime — covered separately).
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
        )
    )
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": _LIST_COMMAND}))
    assert "README.md" in out


def test_run_command_runs_via_shell(workspace):
    """run_command goes through the platform shell, so native shell operators work."""
    _, a, _ = workspace
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
        )
    )
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": "echo one && echo two"}))
    # Exact lines (not substrings): the old argv path would print the literal "one && echo two",
    # so this assertion specifically fails unless the && actually chained two commands.
    assert [line.rstrip() for line in out.splitlines()] == ["one", "two"]


_ENV_PROBE_NAMES = ("A2A_AUTH_TOKEN", "AGENT_NAME", "PROTOAGENT_HOME", "OPENAI_API_KEY", "GH_TOKEN", "KEEP_ME")


def _probe(t, project_dir) -> dict:
    """Print the probe vars from a script file (`"<python>" envprobe.py`)."""
    import sys

    (project_dir / "envprobe.py").write_text(
        "import os\n" + "".join(f"print({n!r}, os.environ.get({n!r}, '<unset>'))\n" for n in _ENV_PROBE_NAMES)
    )
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": f'"{sys.executable}" envprobe.py'}))
    seen = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    assert set(_ENV_PROBE_NAMES) <= set(seen), out  # the probe ran and printed every name
    return seen


def test_run_command_does_not_hand_project_code_the_agents_identity(workspace, monkeypatch):
    """Friction 2026-09-28: pytest under run_command read the live agent's A2A_AUTH_TOKEN and
    AGENT_NAME (2 tests failed) and PROTOAGENT_HOME pointed it at the live instance's data.
    Project code gets neither the agent's identity/instance nor credential-shaped vars."""
    _, a, _ = workspace
    for n in _ENV_PROBE_NAMES:
        monkeypatch.setenv(n, f"live-{n.lower()}")
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
        )
    )
    seen = _probe(t, a)
    for n in ("A2A_AUTH_TOKEN", "AGENT_NAME", "PROTOAGENT_HOME", "OPENAI_API_KEY", "GH_TOKEN"):
        assert seen[n] == "<unset>", (n, seen)
    assert seen["KEEP_ME"] == "live-keep_me"  # ordinary vars pass


def test_run_command_env_passthrough_readmits_named_vars(workspace, monkeypatch):
    _, a, _ = workspace
    for n in _ENV_PROBE_NAMES:
        monkeypatch.setenv(n, f"live-{n.lower()}")
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
            filesystem_run_command_env_passthrough=["GH_TOKEN"],
        )
    )
    seen = _probe(t, a)
    assert seen["GH_TOKEN"] == "live-gh_token" and seen["A2A_AUTH_TOKEN"] == "<unset>"


def test_scrub_agent_env_rules():
    from infra.proc import scrub_agent_env

    env = {
        "PATH": "/bin",
        "HOME": "/h",
        "LANG": "C",
        "NODE_ENV": "test",
        "A2A_AUTH_TOKEN": "t",
        "AGENT_NAME": "n",
        "PROTOAGENT_INSTANCE": "i",
        "PROTOAGENT_BOX_ROOT": "b",
        "OPENAI_API_KEY": "k",
        "gateway_api_key": "k",
        "LANGFUSE_SECRET_KEY": "s",
        "LANGFUSE_PUBLIC_KEY": "p",
        "NPM_TOKEN": "x",
        "DB_PASSWORD": "x",
        "GH_PAT": "x",
        "API_KEY": "x",
    }
    out = scrub_agent_env(env)
    assert out == {"PATH": "/bin", "HOME": "/h", "LANG": "C", "NODE_ENV": "test"}
    assert scrub_agent_env(env, passthrough=["NPM_TOKEN", "PROTOAGENT_INSTANCE"])["NPM_TOKEN"] == "x"
    assert "PROTOAGENT_INSTANCE" in scrub_agent_env(env, passthrough=["PROTOAGENT_INSTANCE"])


def test_run_command_declined_returns_not_raises(workspace, monkeypatch):
    """A declined approval RETURNS a plain result — NOT a ToolException. A decline is
    the operator's deliberate choice, not a failure: raising stamped status="error"
    and the chat rendered an undismissable full-bleed red block. The result names the
    declined command and tells the model not to retry. interrupt() is stubbed to deny."""
    import langgraph.types

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "denied")
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=True,
        )
    )
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": _LIST_COMMAND}))
    assert "declined by the operator" in out
    assert _LIST_COMMAND in out
    assert "Do not re-run" in out


def test_run_command_bypass_skips_approval(workspace, monkeypatch):
    """Bypass-permissions mode (per-turn metadata + host allows): run_command runs WITHOUT the
    approval gate. interrupt() is stubbed to DENY, so if the gate were reached the command would
    raise — a clean run proves it was skipped."""
    import langgraph.types
    from graph.middleware.request_context import request_metadata_scope

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "denied")
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=True,
            filesystem_bypass_allowed=True,
        )
    )
    with request_metadata_scope({"bypass_permissions": True}):
        out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": _LIST_COMMAND}))
    assert "README.md" in out


def test_run_command_bypass_forbidden_by_host_still_gates(workspace, monkeypatch):
    """When the host forbids bypass (filesystem_bypass_allowed=False), caller bypass metadata is
    IGNORED and the approval gate still fires — here stubbed to deny, so the command doesn't run
    and returns the decline result (the gate firing is the point; the decline handling is
    covered by test_run_command_declined_returns_not_raises)."""
    import langgraph.types
    from graph.middleware.request_context import request_metadata_scope

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "denied")
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=True,
            filesystem_bypass_allowed=False,
        )
    )
    with request_metadata_scope({"bypass_permissions": True}):
        out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": "ls"}))
    assert "declined by the operator" in out  # gate fired despite the bypass request


def _gated_run_tools(a):
    return _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=True,
            filesystem_bypass_allowed=True,
        )
    )


def test_a_caller_that_cannot_approve_cannot_bypass(workspace, monkeypatch):
    """`bypass_permissions` is caller-supplied metadata. A caller the server marked as unable
    to approve (the federation tier) must not skip the gate with it — and gets no card to
    answer itself either: the command is refused before any interrupt."""
    import langgraph.types
    from graph.middleware.request_context import current_request_metadata, request_metadata_scope

    _, a, _ = workspace

    def _no_card(payload):
        raise AssertionError("no approval card for a caller that can't approve")

    monkeypatch.setattr(langgraph.types, "interrupt", _no_card)
    t = _gated_run_tools(a)
    with request_metadata_scope({"bypass_permissions": True, "origin": "a2a"}, may_approve=False):
        # Dropped at the binding, so plugin middleware reading the metadata agrees with the gate.
        assert "bypass_permissions" not in current_request_metadata()
        assert current_request_metadata()["origin"] == "a2a"
        out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": _LIST_COMMAND}))
    assert "README.md" not in out
    assert "this caller can't give it" in out


def test_a_caller_that_cannot_approve_cannot_answer_a_parked_card(workspace, monkeypatch):
    """The tool body re-runs under the RESUMING turn. An "approve" from a caller that can't
    approve — its own card or one the operator's turn parked — never counts."""
    from graph.middleware.request_context import caller_may_approve, request_metadata_scope
    from tools.fs_tools import _approved

    assert caller_may_approve() is True  # unbound (in-process) keeps today's behaviour
    assert _approved("approve") is True
    with request_metadata_scope({}, may_approve=False):
        assert caller_may_approve() is False
        for answer in ("approve", True, {"approved": True}, {"decision": "approve"}):
            assert _approved(answer) is False
    assert caller_may_approve() is True  # the scope restores it
    # A nested turn can't hand the authority back, and the metadata-less scope leaves the
    # outer turn's metadata alone.
    from graph.middleware.request_context import approval_authority_scope, current_request_metadata

    with request_metadata_scope({"origin": "a2a"}, may_approve=False):
        with approval_authority_scope(True), request_metadata_scope({"bypass_permissions": True}):
            assert caller_may_approve() is False
        with approval_authority_scope(True):
            assert current_request_metadata() == {"origin": "a2a"}
    with approval_authority_scope(False):
        assert _approved("approve") is False


def test_delete_file_is_declined_for_a_caller_that_cannot_approve(workspace, monkeypatch):
    import langgraph.types
    from graph.middleware.request_context import request_metadata_scope

    _, a, _ = workspace
    (a / "doomed.txt").write_text("x")
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "approve")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    with request_metadata_scope({}, may_approve=False):
        out = asyncio.run(t["delete_file"].ainvoke({"project": "a", "path": "doomed.txt"}))
    assert "not deleted" in out
    assert (a / "doomed.txt").exists()


# ── no_delete fence mode + delete_file (ADR 0083 D5, #2012) ────────────────────


def test_registry_parses_no_delete(workspace):
    """A project's `no_delete: true` config key lands on the Project model."""
    _, a, b = workspace
    from tools.fs_tools import _registry_from_config

    reg = _registry_from_config(
        _Cfg(
            filesystem_projects=[
                {"name": "a", "path": str(a), "write": True, "no_delete": True},
                {"name": "b", "path": str(b), "write": True},
            ]
        )
    )
    assert reg.get("a").no_delete is True
    assert reg.get("b").no_delete is False


def test_list_projects_reports_three_modes(workspace):
    """list_projects labels each mode: ro / rw / rw-no-delete."""
    tmp, a, b = workspace
    c = tmp / "projC"
    c.mkdir()
    t = _tools(
        _Cfg(
            filesystem_projects=[
                {"name": "rw", "path": str(a), "write": True},
                {"name": "ro", "path": str(b)},  # write defaults false
                {"name": "nod", "path": str(c), "write": True, "no_delete": True},
            ]
        )
    )
    out = t["list_projects"].invoke({})
    assert "rw  [rw]" in out
    assert "ro  [ro]" in out
    assert "nod  [rw/no-delete]" in out


def test_delete_file_present_and_refused_when_read_only(workspace):
    """delete_file is always built (it self-gates); a read-only project refuses it."""
    _, _, b = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "b", "path": str(b)}]))  # write:false
    assert "delete_file" in t
    out = t["delete_file"].invoke({"project": "b", "path": "notes.txt"})
    assert "read-only" in out
    assert (b / "notes.txt").exists()  # untouched


def test_delete_file_refused_in_no_delete_project(workspace):
    """A read-write-no-delete project refuses delete_file even though writes are allowed."""
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True, "no_delete": True}]))
    out = t["delete_file"].invoke({"project": "a", "path": "README.md"})
    assert "no_delete" in out
    assert (a / "README.md").exists()  # untouched


def test_delete_file_approved_removes(workspace, monkeypatch):
    """In a read-write project, an APPROVED delete removes the file. interrupt() → approve."""
    import langgraph.types

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "approve")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    assert (a / "README.md").exists()
    out = t["delete_file"].invoke({"project": "a", "path": "README.md"})
    assert "Deleted README.md" in out
    assert not (a / "README.md").exists()


def test_delete_file_declined_keeps_file(workspace, monkeypatch):
    """A DECLINED delete returns a plain decline (not a raise) and leaves the file."""
    import langgraph.types

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "denied")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    out = t["delete_file"].invoke({"project": "a", "path": "README.md"})
    assert "declined by the operator" in out
    assert "Do not retry" in out
    assert (a / "README.md").exists()  # kept


def test_delete_file_floor_not_bypassable(workspace, monkeypatch):
    """The permanent-delete floor ignores bypass-permissions: even with the /bypass toggle
    set (which skips run_command's gate), delete_file still asks — here stubbed to deny, so
    the file survives. This is the key difference from run_command."""
    import langgraph.types
    from graph.middleware.request_context import request_metadata_scope

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "denied")
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a), "write": True}],
            filesystem_bypass_allowed=True,
        )
    )
    with request_metadata_scope({"bypass_permissions": True}):
        out = t["delete_file"].invoke({"project": "a", "path": "README.md"})
    assert "declined by the operator" in out  # gate fired despite bypass
    assert (a / "README.md").exists()  # floor held


@pytest.mark.parametrize("no_delete", [False, True])
def test_delete_file_runs_without_asking_when_the_operator_allows_it(workspace, monkeypatch, no_delete):
    import langgraph.types

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: pytest.fail("asked"))
    project = {"name": "a", "path": str(a), "write": True, "no_delete": no_delete}
    t = _tools(_Cfg(filesystem_projects=[project], filesystem_delete_requires_approval=False))
    out = t["delete_file"].invoke({"project": "a", "path": "README.md"})
    assert ("forbids deletes" if no_delete else "Deleted") in out
    assert (a / "README.md").exists() is no_delete  # a no-delete project still refuses


def test_delete_file_refuses_directory(workspace, monkeypatch):
    """delete_file removes a single file, never a directory tree."""
    import langgraph.types

    _, a, _ = workspace
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "approve")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    out = t["delete_file"].invoke({"project": "a", "path": "src"})
    assert "is a directory" in out
    assert (a / "src").is_dir()  # untouched


# ── config round-trip ──────────────────────────────────────────────────────────


def test_config_parses_filesystem(tmp_path):
    from graph.config import LangGraphConfig

    p = tmp_path / "c.yaml"
    p.write_text(
        "filesystem:\n  enabled: true\n  allow_run: true\n  projects:\n    - {name: orbis, path: /tmp, write: false}\n"
    )
    cfg = LangGraphConfig.from_yaml(p)
    assert cfg.filesystem_enabled is True
    assert cfg.filesystem_allow_run is True
    assert cfg.filesystem_projects[0]["name"] == "orbis"


def test_config_filesystem_default_on_fenced_workspace(tmp_path, monkeypatch):
    """Filesystem is ON by default (fenced to a workspace); run_command stays opt-in."""
    from graph.config import LangGraphConfig

    cfg = LangGraphConfig()
    assert cfg.filesystem_enabled is True
    # run_command is ON now (arbitrary argv, unsandboxed) but gated by HITL
    # approval by default — capable, not dangerous-by-default.
    assert cfg.filesystem_allow_run is True
    assert cfg.filesystem_run_requires_approval is True
    # No explicit projects → a single default `workspace` project, fenced + writable.
    monkeypatch.setenv("PROTOAGENT_WORKSPACE", str(tmp_path / "ws"))
    projects = cfg.effective_filesystem_projects(create=True)
    assert len(projects) == 1
    assert projects[0]["name"] == "workspace" and projects[0]["write"] is True
    assert (tmp_path / "ws").is_dir()  # created


def test_approved_accepts_known_shapes():
    from tools.fs_tools import _approved

    for yes in ("approve", "approved", "Yes", " OK ", True, {"approved": True}, {"decision": "approve"}):
        assert _approved(yes) is True, yes
    for no in ("deny", "denied", "no", "", False, {"approved": False}, {"decision": "deny"}, None):
        assert _approved(no) is False, no


def test_run_command_present_by_default_gated(tmp_path, monkeypatch):
    """Shell is on by default (allow_run) — run_command is built — and approval
    is required by default."""
    from graph.config import LangGraphConfig
    from tools.fs_tools import build_fs_tools

    monkeypatch.setenv("PROTOAGENT_WORKSPACE", str(tmp_path / "ws"))
    cfg = LangGraphConfig()  # defaults: enabled + allow_run + requires_approval
    names = {getattr(t, "name", "") for t in build_fs_tools(cfg)}
    assert "run_command" in names


def test_effective_projects_explicit_wins_and_disabled_is_empty(tmp_path):
    from graph.config import LangGraphConfig

    explicit = [{"name": "repo", "path": str(tmp_path), "write": False}]
    cfg = LangGraphConfig(filesystem_projects=explicit)
    assert cfg.effective_filesystem_projects() == explicit  # explicit registry wins
    off = LangGraphConfig(filesystem_enabled=False)
    assert off.effective_filesystem_projects() == []  # disabled → no projects


# ── run_command shell grammars (#2518) ─────────────────────────────────────────


def test_shell_argv_default_grammars():
    from tools.fs_tools import _platform_shell_argv

    argv, runner = _platform_shell_argv("echo hi", windows=False)
    assert argv == ["/bin/sh", "-c", "echo hi"]
    assert runner == "/bin/sh -c"
    argv, runner = _platform_shell_argv("dir", windows=True)
    # cmd.exe gets a finished command-line STRING, not a list (#3802).
    assert isinstance(argv, str)
    assert argv.lower().split(" /d ", 1)[0].strip('"').endswith("cmd.exe")
    assert argv.endswith(' /d /s /c "dir"')
    assert "cmd.exe" in runner.lower() and runner.endswith("/d /s /c")


def test_cmd_command_line_hands_cmd_the_command_verbatim():
    """#3802: a quoted path used to reach cmd as `\\"C:\\...\\"` (list2cmdline's MSVCRT
    escaping). The built line wraps the command in ONE outer quote pair — which `/s` strips —
    and leaves every quote inside it exactly as typed."""
    from tools.shell import cmd_command_line

    comspec = r"C:\Windows\system32\cmd.exe"
    command = r'"C:\Program Files\Tool\tool.exe" --version & echo "a b"'
    line = cmd_command_line(command, comspec)
    assert line == comspec + ' /d /s /c "' + command + '"'
    assert '\\"' not in line  # no backslash-escaped quotes anywhere
    # What cmd /s /c runs: the text between the first and the last quote after /c.
    after = line.split(" /c ", 1)[1]
    assert after[0] == '"' and after[-1] == '"' and after[1:-1] == command
    # A COMSPEC under a spaced path is itself quoted so CreateProcess finds it.
    spaced = cmd_command_line("ver", r"C:\Program Files\cmd\cmd.exe")
    assert spaced == r'"C:\Program Files\cmd\cmd.exe" /d /s /c "ver"'


def test_shell_argv_powershell_is_encoded_and_unicode_safe():
    """PowerShell rides -EncodedCommand (Base64 UTF-16LE): the exact approved text
    crosses the process boundary with no re-quoting, and non-ASCII survives."""
    import base64

    from tools.fs_tools import _platform_shell_argv

    cmd = "Set-Content -LiteralPath 'PA Windows Tool [café] 日本語.txt' -Value 'café'"
    argv, runner = _platform_shell_argv(cmd, "powershell", windows=True)
    assert argv[0] == "powershell.exe"
    assert argv[1:4] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    decoded = base64.b64decode(argv[4]).decode("utf-16-le")
    assert decoded.endswith(cmd)  # byte-exact inner command, no escaping layer
    assert "OutputEncoding" in decoded  # UTF-8 stdout preamble
    assert "powershell.exe" in runner and "EncodedCommand" in runner
    argv, _ = _platform_shell_argv(cmd, "powershell", windows=False)
    assert argv[0] == "pwsh"


def test_shell_argv_rejects_unknown_and_cross_platform():
    from tools.fs_tools import _platform_shell_argv

    with pytest.raises(ValueError, match="unknown shell"):
        _platform_shell_argv("x", "fish")
    with pytest.raises(ValueError, match="Windows-only"):
        _platform_shell_argv("x", "cmd", windows=False)
    with pytest.raises(ValueError, match="not available on Windows"):
        _platform_shell_argv("x", "sh", windows=True)


def test_run_command_unknown_shell_returns_error(workspace):
    _, a, _ = workspace
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
        )
    )
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": "ls", "shell": "fish"}))
    assert out.startswith("Error:") and "unknown shell" in out


def test_run_command_approval_detail_names_runner(workspace, monkeypatch):
    """The approval payload names the real executable chain, not just the inner
    command — approving PowerShell text that secretly ran under cmd.exe is the
    #2518 failure, so the operator must see the runner before approving."""
    import langgraph.types

    _, a, _ = workspace
    seen: dict = {}

    def fake_interrupt(payload):
        seen.update(payload)
        return "approve"

    monkeypatch.setattr(langgraph.types, "interrupt", fake_interrupt)
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=True,
        )
    )
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": _LIST_COMMAND}))
    assert "README.md" in out
    assert _LIST_COMMAND in seen["detail"]
    assert "runs via:" in seen["detail"]
    assert ("cmd.exe" in seen["detail"].lower()) or ("/bin/sh -c" in seen["detail"])


_PWSH = "powershell.exe" if os.name == "nt" else "pwsh"


@pytest.mark.skipif(shutil.which(_PWSH) is None, reason="PowerShell not installed")
def test_run_command_powershell_unicode_roundtrip(workspace):
    """#2518 acceptance: an ordinary Set-Content whose path and content carry
    spaces, brackets, accents, Japanese, a check mark, and a Greek letter works
    on the FIRST attempt — no [char] reconstruction, no cmd.exe reinterpretation."""
    _, a, _ = workspace
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a), "write": True}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
        )
    )
    name = "PA Windows Tool [café] 日本語.txt"
    cmd = f"Set-Content -LiteralPath '{name}' -Value @('PA-WINDOWS-TOOL-OK','café','日本語 ✓ Ω') -Encoding utf8"
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": cmd, "shell": "powershell"}))
    assert not out.startswith("Error:"), out
    target = a / name
    assert target.exists()
    # utf-8-sig: Windows PowerShell 5.1 writes -Encoding utf8 WITH a BOM, pwsh without.
    text = target.read_bytes().decode("utf-8-sig")
    assert text.splitlines() == ["PA-WINDOWS-TOOL-OK", "café", "日本語 ✓ Ω"]


@pytest.mark.skipif(shutil.which(_PWSH) is None, reason="PowerShell not installed")
def test_run_command_powershell_stdout_unicode(workspace):
    """The UTF-8 output preamble holds: non-ASCII stdout decodes intact instead of
    arriving in the OEM code page as mojibake."""
    _, a, _ = workspace
    t = _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
        )
    )
    out = asyncio.run(
        t["run_command"].ainvoke({"project": "a", "command": "Write-Output 'café ✓ 日本語'", "shell": "powershell"})
    )
    assert "café ✓ 日本語" in out


# ── #2586: line endings survive the round trip, on every platform ─────────────


_UTF8_SAMPLE = "ASCII=PA-GEMMA-UTF8-OK\nLatin=café\nJapanese=日本語\nSymbols=✓ Ω\nFinal=line-5"


def test_write_file_keeps_lf_as_lf_on_disk(workspace):
    """The reported bug: on Windows, text mode rewrote every requested \\n as \\r\\n, so the
    file the agent asked for is not the file on disk. Asserted on BYTES — reading it back
    through Python's text mode is exactly the check that masked it."""
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    t["write_file"].invoke({"project": "a", "path": "lf.txt", "content": _UTF8_SAMPLE})

    raw = (a / "lf.txt").read_bytes()
    assert b"\r\n" not in raw
    assert raw.count(b"\n") == 4
    assert raw == _UTF8_SAMPLE.encode("utf-8")  # byte-exact, non-ASCII included
    assert not raw.endswith(b"\n")  # no trailing newline was added either


def test_write_file_preserves_crlf_when_that_is_what_was_asked_for(workspace):
    """Verbatim cuts both ways — content that wants CRLF still gets CRLF."""
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    t["write_file"].invoke({"project": "a", "path": "crlf.txt", "content": "one\r\ntwo\r\n"})

    assert (a / "crlf.txt").read_bytes() == b"one\r\ntwo\r\n"


def test_read_file_does_not_mask_crlf(workspace):
    """The second half of the defect: read_file normalized \\r\\n back to \\n, so an agent
    comparing what it wrote to what it read got a false PASS."""
    _, a, _ = workspace
    (a / "win.txt").write_bytes(b"one\r\ntwo\r\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    assert t["read_file"].invoke({"project": "a", "path": "win.txt"}) == "one\r\ntwo\r\n"


# ── read_file memoization (opt-in, tools.memoize_reads.enabled) ────────────────
# Found via a live-session transcript audit: the same file, read twice non-
# consecutively in one turn, returned byte-identical truncated content both times.

# write_text() applies platform newline translation (CRLF on Windows) — fine for
# the workspace fixture's src/main.py, which every OTHER test here only substring-
# checks, but wrong for these tests' exact `==` comparisons. write_bytes() with an
# explicit LF payload keeps the on-disk content (and therefore read_file's verbatim
# output) identical across platforms, matching read_file's own no-normalization
# contract (test_read_file_does_not_mask_crlf).
_EXACT_CONTENT = "print('hello')\nTODO: fix\n"


def _write_exact(a) -> str:
    (a / "exact.py").write_bytes(_EXACT_CONTENT.encode("utf-8"))
    return "exact.py"


def _msgs(*events):
    """Build a turn's message list from ("read"|"write"|"human", ...) shorthand.

    ("human",) -> HumanMessage marking the turn boundary
    ("read", id, project, path, offset, result) -> AIMessage(tool_calls=[...]) + ToolMessage
    ("write", id, project, path) -> AIMessage(tool_calls=[write_file]) + ToolMessage
    """
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    out = []
    for ev in events:
        kind = ev[0]
        if kind == "human":
            out.append(HumanMessage(content="go"))
        elif kind == "read":
            _, cid, project, path, offset, result = ev
            args = {"project": project, "path": path, "offset": offset}
            out.append(AIMessage(content="", tool_calls=[{"name": "read_file", "args": args, "id": cid}]))
            out.append(ToolMessage(content=result, tool_call_id=cid, name="read_file"))
        elif kind == "write":
            _, cid, project, path = ev
            out.append(
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "write_file", "args": {"project": project, "path": path, "content": "x"}, "id": cid}
                    ],
                )
            )
            out.append(ToolMessage(content="Overwrote.", tool_call_id=cid, name="write_file"))
    return out


def test_memoization_off_by_default_always_reads_for_real(workspace):
    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))
    state = {"messages": _msgs(("human",), ("read", "1", "a", p, 1, "STALE CACHED CONTENT"))}
    out = t["read_file"].invoke({"project": "a", "path": p, "state": state})
    assert out == _EXACT_CONTENT  # the REAL file content, cache ignored


def test_memoization_serves_a_pointer_not_the_content_again(workspace):
    # The saving is real context tokens, not just a skipped disk read — a hit
    # returns a short pointer, not the (possibly huge) content a second time.
    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {"messages": _msgs(("human",), ("read", "1", "a", p, 1, "CACHED CONTENT"))}
    out = t["read_file"].invoke({"project": "a", "path": p, "state": state})
    assert out != "CACHED CONTENT"
    assert "unchanged" in out and f"a/{p}" in out


def test_memoization_a_write_to_the_same_path_invalidates_the_cache(workspace):
    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {
        "messages": _msgs(
            ("human",),
            ("read", "1", "a", p, 1, "STALE — before the write"),
            ("write", "2", "a", p),
        )
    }
    out = t["read_file"].invoke({"project": "a", "path": p, "state": state})
    assert out == _EXACT_CONTENT  # re-read for real, not the stale cache


def test_memoization_a_different_offset_is_not_treated_as_the_same_call(workspace):
    # Pagination and memoization must compose: reading a DIFFERENT chunk of the
    # same file is not a repeat, even though (project, path) matches.
    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {"messages": _msgs(("human",), ("read", "1", "a", p, 1, "chunk at line 1"))}
    out = t["read_file"].invoke({"project": "a", "path": p, "offset": 2, "state": state})
    assert out != "chunk at line 1"
    assert out.startswith(_EXACT_CONTENT.splitlines(keepends=True)[1])  # the real file's second line onward


def test_memoization_a_different_limit_is_not_treated_as_the_same_call(workspace):
    # Same idea, the other axis: a wider/narrower window at the SAME offset is
    # still a different chunk, not a repeat.
    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {"messages": _msgs(("human",), ("read", "1", "a", p, 1, "stale, limit=1 worth of content"))}
    out = t["read_file"].invoke({"project": "a", "path": p, "offset": 1, "limit": 2, "state": state})
    assert out == _EXACT_CONTENT  # re-read for real — limit differs from the cached call's default


def test_memoization_an_unset_limit_and_an_explicit_default_sized_limit_are_not_the_same_call(workspace):
    # An UNSET limit and an explicit limit=_DEFAULT_READ_LINES both normalize to
    # the same numeric value, but they can return DIFFERENT content — unset
    # auto-extends past the default line count when the whole remainder still
    # fits the char cap; an explicit limit never does. The numeric value alone
    # is not a safe memoization key.
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from tools.fs_tools import _DEFAULT_READ_LINES

    _, a, _ = workspace
    n = _DEFAULT_READ_LINES + 500  # over the default line count, tiny in chars
    body = "".join(f"{i}\n" for i in range(n)).encode("utf-8")
    (a / "many.txt").write_bytes(body)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )

    # Cached: an EXPLICIT limit=_DEFAULT_READ_LINES call (truncated at exactly
    # that many lines) must not serve a later UNSET-limit call — that call would
    # for real return the auto-extended WHOLE file, strictly more content.
    explicit_cached_state = {
        "messages": [
            HumanMessage(content="go"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"project": "a", "path": "many.txt", "limit": _DEFAULT_READ_LINES},
                        "id": "1",
                    }
                ],
            ),
            ToolMessage(content="TRUNCATED — stands in for the real limited page", tool_call_id="1", name="read_file"),
        ]
    }
    unset_call = t["read_file"].invoke({"project": "a", "path": "many.txt", "state": explicit_cached_state})
    assert "TRUNCATED" not in unset_call  # NOT served the truncated cache as "unchanged"
    assert unset_call == body.decode("utf-8")  # real read — the full, auto-extended file

    # And the reverse: cached UNSET-limit call must not serve a later EXPLICIT
    # limit=_DEFAULT_READ_LINES call — that call must actually truncate.
    unset_cached_state = {
        "messages": [
            HumanMessage(content="go"),
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"project": "a", "path": "many.txt"}, "id": "1"}],
            ),
            ToolMessage(
                content="WHOLE_FILE — stands in for the real auto-extended page", tool_call_id="1", name="read_file"
            ),
        ]
    }
    explicit_call = t["read_file"].invoke(
        {"project": "a", "path": "many.txt", "limit": _DEFAULT_READ_LINES, "state": unset_cached_state}
    )
    assert "WHOLE_FILE" not in explicit_call  # NOT served the unset-limit cache as "unchanged"
    assert "call again" in explicit_call  # real read — genuinely truncated at the explicit limit


def test_memoization_normalizes_the_cached_calls_pagination_the_same_way_read_file_does(workspace):
    # A cached call's explicit offset=0/limit=0 must compare as read_file itself
    # would clamp them (max(1, v)) — NOT jump to the unrelated defaults via a
    # naive `v or default` fallback, which would (wrongly) treat limit=0 as if
    # it read 1000 lines instead of the 1 it actually reads.
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {
        "messages": [
            HumanMessage(content="go"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"project": "a", "path": p, "offset": 0, "limit": 0}, "id": "1"}
                ],
            ),
            ToolMessage(content="cached at the clamped (1, 1)", tool_call_id="1", name="read_file"),
        ]
    }
    # A fresh call with the SAME effective (offset=1, limit=1) the cached 0/0 call
    # actually clamped to — must hit the cache.
    hit = t["read_file"].invoke({"project": "a", "path": p, "offset": 1, "limit": 1, "state": state})
    assert "unchanged" in hit

    # A fresh call at the DEFAULT limit (1000) is a genuinely different chunk —
    # must NOT hit the cache just because 0 is falsy.
    miss = t["read_file"].invoke({"project": "a", "path": p, "offset": 1, "state": state})
    assert miss == _EXACT_CONTENT


def test_memoization_a_different_path_is_not_confused_with_the_cached_one(workspace):
    _, a, _ = workspace
    p = _write_exact(a)
    (a / "other.py").write_bytes(b"different file")
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {"messages": _msgs(("human",), ("read", "1", "a", p, 1, "cached content"))}
    out = t["read_file"].invoke({"project": "a", "path": "other.py", "state": state})
    assert out == "different file"


def test_memoization_only_scans_the_current_turn(workspace):
    # A read from a PRIOR turn must not be treated as still valid this turn.
    from langchain_core.messages import HumanMessage

    _, a, _ = workspace
    p = _write_exact(a)
    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {
        "messages": [
            *_msgs(("human",), ("read", "1", "a", p, 1, "turn 1's cached content")),
            HumanMessage(content="turn 2"),
        ]
    }
    out = t["read_file"].invoke({"project": "a", "path": p, "state": state})
    assert out == _EXACT_CONTENT  # re-read — the cached read belongs to turn 1


def test_memoization_an_errored_prior_read_is_not_served_as_a_cached_success(workspace):
    _, a, _ = workspace
    p = _write_exact(a)
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    t = _tools(
        _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}], tools_memoize_reads_enabled=True)
    )
    state = {
        "messages": [
            HumanMessage(content="go"),
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"project": "a", "path": p}, "id": "1"}]),
            ToolMessage(content="Error: cannot read", tool_call_id="1", name="read_file", status="error"),
        ]
    }
    out = t["read_file"].invoke({"project": "a", "path": p, "state": state})
    assert out == _EXACT_CONTENT  # a real read, not the errored one echoed back


def test_write_then_read_round_trips_exactly(workspace):
    """What the agent's own verification actually depends on."""
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    t["write_file"].invoke({"project": "a", "path": "rt.txt", "content": _UTF8_SAMPLE})

    assert t["read_file"].invoke({"project": "a", "path": "rt.txt"}) == _UTF8_SAMPLE


def test_edit_file_does_not_convert_a_crlf_file_to_lf(workspace):
    """An LF needle against a CRLF file must still match — and must not rewrite the file's
    other line endings as a side effect of a one-line edit."""
    _, a, _ = workspace
    (a / "win.txt").write_bytes(b"alpha\r\nbravo\r\ncharlie\r\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    out = t["edit_file"].invoke({"project": "a", "path": "win.txt", "old": "bravo\ncharlie", "new": "bravo\ndelta"})

    assert "Edited" in out
    assert (a / "win.txt").read_bytes() == b"alpha\r\nbravo\r\ndelta\r\n"  # CRLF throughout


def test_edit_file_keeps_lf_file_as_lf(workspace):
    _, a, _ = workspace
    (a / "unix.txt").write_bytes(b"alpha\nbravo\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    t["edit_file"].invoke({"project": "a", "path": "unix.txt", "old": "bravo", "new": "charlie"})

    assert (a / "unix.txt").read_bytes() == b"alpha\ncharlie\n"


def test_edit_file_still_rejects_an_ambiguous_needle_in_a_crlf_file(workspace):
    """The uniqueness guard must count matches in the CONVERTED needle, not the original —
    otherwise a CRLF file silently loses the ambiguity check."""
    _, a, _ = workspace
    (a / "dup.txt").write_bytes(b"x\r\ny\r\nx\r\ny\r\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    out = t["edit_file"].invoke({"project": "a", "path": "dup.txt", "old": "x\ny", "new": "z"})

    assert out.startswith("Error:") and "not unique" in out


def test_the_newline_translation_that_bit_windows_is_disabled(tmp_path):
    """The write-side defect is invisible on this platform, so reproduce the mechanism
    explicitly rather than trusting a green test on macOS/Linux.

    Text mode with the default ``newline=None`` writes ``os.linesep`` for every ``\\n`` — which
    IS ``\\r\\n`` on Windows and ``\\n`` here. Opening with ``newline="\\r\\n"`` performs that
    same translation on any platform, so the first half below is the reported corruption,
    reproduced locally; the second half is the fix.
    """
    from tools.fs_tools import _write_text_verbatim

    p = tmp_path / "sim.txt"
    with p.open("w", encoding="utf-8", newline="\r\n") as f:  # what Windows' default does
        f.write("a\nb\n")
    assert p.read_bytes() == b"a\r\nb\r\n"  # ← the bug

    _write_text_verbatim(p, "a\nb\n")
    assert p.read_bytes() == b"a\nb\n"  # ← the fix, same platform, same call shape


# ── live registry lookup: mid-turn registrations are visible same-turn (#2836) ─


def _wire_live_config(monkeypatch, initial):
    """Wire ``HOST.config`` the way the server does (a getter for the LIVE config)
    and return a setter that swaps in a replacement — what ``apply_settings``'
    reload does to ``STATE.graph_config`` while the old tool closures keep running."""
    from graph.plugins.host import HOST

    state = {"cfg": initial}
    monkeypatch.setattr(HOST, "config", lambda: state["cfg"])

    def swap(cfg):
        state["cfg"] = cfg

    return swap


def test_project_registered_mid_turn_is_visible_same_turn(workspace, monkeypatch):
    """The #2836 fix: the tools are built ONCE (long-lived closures), then the live
    config gains a project — the way onboard_project's apply_settings lands mid-turn.
    Every fs tool must see it on its very next call, without a graph rebuild."""
    _, a, b = workspace
    entry_a = {"name": "a", "path": str(a), "write": True}
    swap = _wire_live_config(monkeypatch, _Cfg(filesystem_projects=[entry_a]))
    t = _tools(_Cfg(filesystem_projects=[entry_a]))

    assert "projB" not in t["list_projects"].invoke({})
    assert "unknown project" in t["list_dir"].invoke({"project": "b", "path": "."})

    # onboard_project succeeded: the live config now carries b. Same closures.
    swap(_Cfg(filesystem_projects=[entry_a, {"name": "b", "path": str(b)}]))

    listed = t["list_projects"].invoke({})
    assert "- b " in listed and str(b) in listed
    assert "notes.txt" in t["list_dir"].invoke({"project": "b", "path": "."})
    assert "read only" in t["read_file"].invoke({"project": "b", "path": "notes.txt"})
    assert "notes.txt" in t["find_files"].invoke({"project": "b", "pattern": "**/*.txt"})
    assert "notes.txt" in t["search_files"].invoke({"project": "b", "query": "read only"})

    # The refreshed registry is a real fence, not just a name list: the new
    # project keeps its mode (registered read-only) and its path containment.
    assert "read-only" in t["write_file"].invoke({"project": "b", "path": "x.txt", "content": "hi"})
    assert "escapes" in t["read_file"].invoke({"project": "b", "path": "../projA/README.md"})
    # ... and the pre-registered project is untouched by the refresh.
    assert "hello" in t["read_file"].invoke({"project": "a", "path": "src/main.py"})

    # Symmetric: a project dropped from the live config disappears immediately too.
    swap(_Cfg(filesystem_projects=[entry_a]))
    assert "unknown project" in t["list_dir"].invoke({"project": "b", "path": "."})


def test_unwired_or_broken_host_falls_back_to_build_config(workspace, monkeypatch):
    """No server (``HOST.config`` unwired) → the build-time config is the registry
    source, exactly the old snapshot behavior. A getter that RAISES (a mid-reload
    race) must degrade the same way — the live seam never breaks a tool call."""
    from graph.plugins.host import HOST

    _, a, _ = workspace
    cfg = _Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}])

    monkeypatch.setattr(HOST, "config", None)  # headless/test: the seam is not wired
    t = _tools(cfg)
    assert "hello" in t["read_file"].invoke({"project": "a", "path": "src/main.py"})

    def _boom():
        raise RuntimeError("config store mid-reload")

    monkeypatch.setattr(HOST, "config", _boom)  # wired but broken: fall back, don't raise
    assert "- a " in t["list_projects"].invoke({})
    assert "hello" in t["read_file"].invoke({"project": "a", "path": "src/main.py"})
    assert "README.md" in t["list_dir"].invoke({"project": "a", "path": "."})


def test_live_getter_returning_none_falls_back_to_build_config(workspace, monkeypatch):
    """A wired getter that returns ``None`` (server mid-swap) is the third seam
    failure shape — same fallback, same snapshot behavior."""
    from graph.plugins.host import HOST

    _, a, _ = workspace
    monkeypatch.setattr(HOST, "config", lambda: None)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    assert "hello" in t["read_file"].invoke({"project": "a", "path": "src/main.py"})


# ── #3400: parallel edits must not clobber each other ────────────────────────────────
def _same_snapshot_gate(monkeypatch, module, attr):
    """Force two callers to read the SAME snapshot before either writes.

    A plain start-barrier only releases both threads before the call — it does not stop
    one from finishing entirely before the other reads, so an unlocked implementation
    could still pass by luck. Gating INSIDE the read removes that luck: with no lock both
    readers meet at the barrier holding identical text, so the second write must clobber
    the first. With the lock, the second reader can't arrive (the first still holds it),
    the barrier times out, and the edit proceeds correctly — which is why the timeout is
    short and a broken barrier is not an error here.
    """
    import threading

    real = getattr(module, attr)
    barrier = threading.Barrier(2)

    def gated(*args, **kwargs):
        out = real(*args, **kwargs)
        try:
            barrier.wait(timeout=0.3)
        except threading.BrokenBarrierError:
            pass  # serialised: the other caller can't be here, which is the point
        return out

    monkeypatch.setattr(module, attr, gated)


def test_parallel_edit_file_calls_both_land(workspace, monkeypatch):
    """Two edits to ONE file from different threads must both survive.

    `edit_file` is a read-modify-write and the harness runs independent tool calls in
    PARALLEL. Unserialised, both read the original, each applies its own replacement to
    that snapshot, and the second write wins — silently discarding the first while BOTH
    return "Edited". Non-overlapping edits are the worst case, because they're exactly
    what a model expects to be safe to parallelise: the reported incident ended with the
    agent telling its operator a claim had been removed from a CV while it was still
    there. The barrier makes the interleaving deterministic rather than hoping for it.
    """
    import threading

    from tools import fs_tools

    _, a, _ = workspace
    (a / "cv.md").write_text("SUMMARY: 8+ years of experience.\n\nEXPERIENCE\n- one\n")
    _same_snapshot_gate(monkeypatch, fs_tools, "_read_text_verbatim")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    start = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def edit(old: str, new: str):
        start.wait(timeout=5)
        out = t["edit_file"].invoke({"project": "a", "path": "cv.md", "old": old, "new": new})
        with lock:
            results.append(out)

    threads = [
        threading.Thread(target=edit, args=("8+ years of experience", "experience")),
        threading.Thread(target=edit, args=("- one\n", "- one\n\nEDUCATION\n- degree\n")),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)

    assert all("Edited" in r for r in results), results
    final = (a / "cv.md").read_text()
    # Both edits present — the whole point. Before the fix one of these was gone while
    # both calls reported success.
    assert "8+ years" not in final
    assert "EDUCATION" in final


def test_edit_file_serialises_per_path_not_globally(workspace):
    """Different files must still edit concurrently — the lock is keyed by path, so a
    slow edit to one file can't serialise the whole agent's filesystem work."""
    from tools.fs_tools import _edit_lock

    _, a, _ = workspace
    one, two = a / "one.txt", a / "two.txt"
    one.write_text("x")
    two.write_text("x")
    assert _edit_lock(one) is not _edit_lock(two)
    assert _edit_lock(one) is _edit_lock(one)


# ── atomic writes: a reader never sees a truncated file ──────────────────────────────
def test_write_is_atomic_replace_and_keeps_existing_mode(tmp_path, monkeypatch):
    """The target is swapped in with ``os.replace`` from a fully-written temp — never
    truncated in place — and an existing file's permission bits survive the swap."""
    from tools import fs_tools

    p = tmp_path / "conf.json"
    p.write_bytes(b'{"old": true}\n')  # bytes: write_text would emit CRLF on Windows
    if os.name != "nt":
        os.chmod(p, 0o640)

    seen: list[bytes] = []
    real_replace = os.replace

    def spying_replace(src, dst):
        # At the instant of the swap the target still holds the OLD, complete bytes and
        # the temp holds the NEW, complete bytes — there is no empty window.
        seen.append(Path(dst).read_bytes())
        seen.append(Path(src).read_bytes())
        return real_replace(src, dst)

    monkeypatch.setattr(fs_tools.os, "replace", spying_replace)
    fs_tools._write_text_verbatim(p, '{"new": true}\n')

    assert seen == [b'{"old": true}\n', b'{"new": true}\n']
    assert p.read_bytes() == b'{"new": true}\n'
    if os.name != "nt":
        assert (p.stat().st_mode & 0o777) == 0o640
    assert [x.name for x in tmp_path.iterdir()] == ["conf.json"]  # no temp left behind


def test_new_file_gets_umask_mode_not_owner_only(tmp_path):
    """A brand-new file gets what ``open("w")`` would give it (0o666 & ~umask), not the
    0o600 a mkstemp-based temp would silently carry over."""
    if os.name == "nt":
        pytest.skip("POSIX permission bits")
    from tools.fs_tools import _write_text_verbatim

    ref = tmp_path / "ref.txt"
    ref.write_text("x")
    p = tmp_path / "new.txt"
    _write_text_verbatim(p, "x")
    assert (p.stat().st_mode & 0o777) == (ref.stat().st_mode & 0o777)


def test_failed_write_leaves_original_intact_and_no_temp(tmp_path, monkeypatch):
    from tools import fs_tools

    p = tmp_path / "data.json"
    p.write_text('{"keep": 1}\n')

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(fs_tools.os, "fsync", boom)
    with pytest.raises(OSError, match="disk full"):
        fs_tools._write_text_verbatim(p, '{"lost": 2}\n')

    assert p.read_text() == '{"keep": 1}\n'
    assert [x.name for x in tmp_path.iterdir()] == ["data.json"]


def test_atomic_write_keeps_verbatim_newlines(tmp_path):
    from tools.fs_tools import _write_text_verbatim

    p = tmp_path / "mixed.txt"
    _write_text_verbatim(p, "a\nb\r\nc")
    assert p.read_bytes() == b"a\nb\r\nc"


def test_write_file_serialises_with_edit_file(workspace, monkeypatch):
    """``write_file`` takes the same per-path lock as ``edit_file``. Unlocked, an edit that
    read the file before a concurrent write and wrote after it silently reverted the write
    while both calls reported success. The gate makes both callers read the same snapshot
    when nothing serialises them."""
    import threading

    from tools import fs_tools

    _, a, _ = workspace
    (a / "notes.md").write_text("status: open\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))

    # edit_file reads, then parks until write_file has had its chance to run.
    edit_has_read = threading.Event()
    real_read = fs_tools._read_text_verbatim

    def gated_read(*args, **kwargs):
        out = real_read(*args, **kwargs)
        edit_has_read.set()
        threading.Event().wait(0.3)  # write_file, if unlocked, lands in this window
        return out

    monkeypatch.setattr(fs_tools, "_read_text_verbatim", gated_read)
    results: dict[str, str] = {}

    def do_edit():
        results["edit"] = t["edit_file"].invoke(
            {"project": "a", "path": "notes.md", "old": "status: open", "new": "status: done"}
        )

    def do_write():
        edit_has_read.wait(timeout=5)
        results["write"] = t["write_file"].invoke(
            {"project": "a", "path": "notes.md", "content": "status: open\nowner: kj\n"}
        )

    threads = [threading.Thread(target=do_edit), threading.Thread(target=do_write)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)

    assert "Edited" in results["edit"], results
    assert "Overwrote" in results["write"], results
    # Serialised: the edit finished first, then the whole-file write landed on top. Unlocked,
    # the edit's stale snapshot would have been written last and dropped "owner: kj".
    assert (a / "notes.md").read_text() == "status: open\nowner: kj\n"


# ── view_image (#4749) ────────────────────────────────────────────────────────

# A PNG signature + filler — enough for the extension map and for the multimodal
# helper (image_limits leaves an undecodable-but-signed blob unchanged); no real
# pixels needed to exercise the envelope.
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"x" * 64


def test_view_image_is_registered_whenever_read_file_is(workspace):
    _, a, _ = workspace
    names = {t.name for t in build_fs_tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))}
    assert {"read_file", "view_image"} <= names


def test_view_image_png_returns_a_multimodal_envelope(workspace):
    from graph.multimodal import is_multimodal_result, parse_multimodal_result

    _, a, _ = workspace
    (a / "shot.png").write_bytes(_PNG_BYTES)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = t["view_image"].invoke({"project": "a", "path": "shot.png"})
    assert is_multimodal_result(out)
    env = parse_multimodal_result(out)
    assert len(env["images"]) == 1
    assert env["images"][0]["mime"] == "image/png"
    # The text part names project/path, the byte size and the mime.
    assert "a/shot.png" in env["text"]
    assert str(len(_PNG_BYTES)) in env["text"]
    assert "image/png" in env["text"]


@pytest.mark.parametrize(
    "name,mime",
    [("p.png", "image/png"), ("p.jpg", "image/jpeg"), ("p.jpeg", "image/jpeg"), ("p.webp", "image/webp")],
)
def test_view_image_maps_each_extension_to_its_mime(workspace, name, mime):
    from graph.multimodal import parse_multimodal_result

    _, a, _ = workspace
    (a / name).write_bytes(_PNG_BYTES)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    env = parse_multimodal_result(t["view_image"].invoke({"project": "a", "path": name}))
    assert env is not None and env["images"][0]["mime"] == mime


def test_view_image_fence_violation_is_an_error(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = t["view_image"].invoke({"project": "a", "path": "../../etc/hosts.png"})
    assert out.startswith("Error:")


def test_view_image_missing_file_is_an_error(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = t["view_image"].invoke({"project": "a", "path": "nope.png"})
    assert out.startswith("Error:") and "no such file" in out


def test_view_image_rejects_a_non_image_extension(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    # README.md exists in the fixture — a real file, just not a viewable image.
    out = t["view_image"].invoke({"project": "a", "path": "README.md"})
    assert out.startswith("Error:") and "view_image supports" in out


def test_read_file_on_an_image_points_at_view_image(workspace):
    _, a, _ = workspace
    (a / "shot.png").write_bytes(_PNG_BYTES)
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = t["read_file"].invoke({"project": "a", "path": "shot.png"})
    assert out.startswith("Error:") and "view_image" in out


def test_read_file_on_text_is_unchanged_by_the_image_guard(workspace):
    _, a, _ = workspace
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    assert "hello" in t["read_file"].invoke({"project": "a", "path": "src/main.py"})


def test_view_image_is_an_inherited_read_tool_like_read_file(workspace):
    """The gating contract: `read_file` bounces image paths to `view_image`, so a
    subagent that inherits `read_file` MUST also inherit `view_image` — otherwise the
    error points at a tool it never received. Both are core reads, so
    `inherited_read_tools` selects them together (#4749 review)."""
    from types import SimpleNamespace

    from graph.tool_access import inherited_read_tools, is_read_tool

    _, a, _ = workspace
    tools = build_fs_tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    by_name = {t.name: t for t in tools}
    assert is_read_tool(by_name["view_image"]) and is_read_tool(by_name["read_file"])
    inherited = {t.name for t in inherited_read_tools(tools, SimpleNamespace(tools_subagent_only=[]))}
    assert {"read_file", "view_image"} <= inherited


def test_view_image_refuses_an_oversized_file_without_reading_it(workspace, monkeypatch):
    """A huge or misnamed file is refused from its size, before the multimodal helper
    reads and base64-encodes the whole thing into memory."""
    import tools.fs_tools as fs_mod

    _, a, _ = workspace
    monkeypatch.setattr(fs_mod, "_MAX_IMAGE_SOURCE_BYTES", 16)
    (a / "huge.png").write_bytes(_PNG_BYTES)  # 72 bytes > the patched 16-byte cap
    t = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = t["view_image"].invoke({"project": "a", "path": "huge.png"})
    assert out.startswith("Error:") and "view_image limit" in out


# ── edit_file list form (#5098) ────────────────────────────────────────────────


def _rw(a):
    return _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a), "write": True}]))


def test_edit_file_applies_a_list_of_edits_in_one_call(workspace, monkeypatch):
    """Three sites, one call: one write, one announcement — and the third pair matches text
    that only exists because the second pair inserted it."""
    from tools import fs_tools

    _, a, _ = workspace
    (a / "m.py").write_bytes(b"alpha = 1\nbravo = 2\ncharlie = 3\n")
    t = _rw(a)
    calls = {"write": 0, "announce": 0}
    real_write = fs_tools._write_text_verbatim

    def counting_write(path, text):
        calls["write"] += 1
        real_write(path, text)

    monkeypatch.setattr(fs_tools, "_write_text_verbatim", counting_write)
    monkeypatch.setattr(
        fs_tools, "_announce_change", lambda *args: calls.__setitem__("announce", calls["announce"] + 1)
    )

    out = t["edit_file"].invoke(
        {
            "project": "a",
            "path": "m.py",
            "edits": [
                {"old": "alpha = 1", "new": "alpha = 10"},
                {"old": "bravo = 2", "new": "delta = 4"},
                {"old": "delta = 4", "new": "delta = 40"},
            ],
        }
    )

    assert out == "Edited m.py (3 edits)."
    assert (a / "m.py").read_bytes() == b"alpha = 10\ndelta = 40\ncharlie = 3\n"
    assert calls == {"write": 1, "announce": 1}


@pytest.mark.parametrize(
    "edits, expected",
    [
        # Pair 1 creates a second "y = 1", so pair 2's needle is ambiguous at its turn.
        (
            [{"old": "x = 1", "new": "y = 1"}, {"old": "y = 1", "new": "z"}],
            "Error: edit 2 of 2: old=y = 1… not unique (2 matches) — add context",
        ),
        # Pair 1 removes the text pair 2 was written against.
        (
            [{"old": "x = 1\n", "new": ""}, {"old": "x = 1\ny", "new": "q"}, {"old": "y = 1", "new": "w"}],
            "Error: edit 2 of 3: old=x = 1⏎y… not found",
        ),
    ],
)
def test_edit_file_list_failure_names_the_pair_and_writes_nothing(workspace, monkeypatch, edits, expected):
    from tools import fs_tools

    _, a, _ = workspace
    before = b"x = 1\ny = 1\n"
    (a / "m.py").write_bytes(before)
    t = _rw(a)
    announced = []
    monkeypatch.setattr(fs_tools, "_announce_change", lambda *args: announced.append(args))

    out = t["edit_file"].invoke({"project": "a", "path": "m.py", "edits": edits})

    assert out == expected
    assert (a / "m.py").read_bytes() == before
    assert announced == []


def test_edit_file_list_error_truncates_the_needle_preview_to_60_chars(workspace):
    _, a, _ = workspace
    (a / "m.py").write_bytes(b"x\n")
    needle = "n" * 80

    out = _rw(a)["edit_file"].invoke({"project": "a", "path": "m.py", "edits": [{"old": needle, "new": "y"}]})

    assert out == f"Error: edit 1 of 1: old={'n' * 60}… not found"


def test_edit_file_list_keeps_crlf_endings(workspace):
    """LF-written pairs apply to a CRLF file, including a later pair matching text an earlier
    pair inserted, and every line ending stays CRLF."""
    _, a, _ = workspace
    (a / "win.txt").write_bytes(b"alpha\r\nbravo\r\ncharlie\r\ndelta\r\n")

    out = _rw(a)["edit_file"].invoke(
        {
            "project": "a",
            "path": "win.txt",
            "edits": [
                {"old": "alpha\nbravo", "new": "alpha\nxray\nbravo"},
                {"old": "xray\nbravo", "new": "yankee\nbravo"},
                {"old": "delta", "new": "echo"},
            ],
        }
    )

    assert out == "Edited win.txt (3 edits)."
    assert (a / "win.txt").read_bytes() == b"alpha\r\nyankee\r\nbravo\r\ncharlie\r\necho\r\n"


def test_edit_file_list_ambiguity_is_counted_in_the_crlf_needle(workspace):
    _, a, _ = workspace
    before = b"x\r\ny\r\nx\r\ny\r\n"
    (a / "dup.txt").write_bytes(before)

    out = _rw(a)["edit_file"].invoke({"project": "a", "path": "dup.txt", "edits": [{"old": "x\ny", "new": "z"}]})

    assert out == "Error: edit 1 of 1: old=x⏎y… not unique (2 matches) — add context"
    assert (a / "dup.txt").read_bytes() == before


@pytest.mark.parametrize(
    "args, expected",
    [
        (
            {"old": "one", "new": "uno", "edits": [{"old": "two", "new": "dos"}]},
            "Error: pass either old/new or edits, not both.",
        ),
        ({"new": "uno", "edits": [{"old": "two", "new": "dos"}]}, "Error: pass either old/new or edits, not both."),
        ({}, "Error: pass old/new or a non-empty edits list."),
        ({"edits": []}, "Error: pass old/new or a non-empty edits list."),
        ({"old": "", "new": "uno"}, "Error: pass old/new or a non-empty edits list."),
        ({"old": "one", "new": "one"}, "Error: `old` and `new` are identical — nothing to change."),
        (
            {"edits": [{"old": "one", "new": "uno"}, {"old": "", "new": "dos"}]},
            "Error: edit 2 of 2: `old` is empty.",
        ),
        (
            {"edits": [{"old": "one", "new": "uno"}, {"old": "two", "new": "two"}, {"old": "x", "new": "y"}]},
            "Error: edit 2 of 3: `old` and `new` are identical — nothing to change.",
        ),
        ({"edits": [{"old": "one"}]}, "Error: edit 1 of 1: needs string `old` and `new` keys."),
    ],
)
def test_edit_file_rejects_malformed_arguments_without_touching_the_file(workspace, monkeypatch, args, expected):
    from tools import fs_tools

    _, a, _ = workspace
    before = b"one\r\ntwo\n"
    (a / "m.txt").write_bytes(before)
    t = _rw(a)

    def no_read(path):
        raise AssertionError("argument errors must be reported before the file is read")

    monkeypatch.setattr(fs_tools, "_read_text_verbatim", no_read)

    out = t["edit_file"].invoke({"project": "a", "path": "m.txt", **args})

    assert out == expected
    assert (a / "m.txt").read_bytes() == before


def test_edit_file_list_form_respects_the_read_only_fence(workspace):
    _, _, b = workspace
    (b / "ro.txt").write_bytes(b"one\n")
    t = _tools(_Cfg(filesystem_projects=[{"name": "b", "path": str(b), "write": False}]))

    out = t["edit_file"].invoke({"project": "b", "path": "ro.txt", "edits": [{"old": "one", "new": "uno"}]})

    assert out.startswith("Error:") and "read-only" in out
    assert (b / "ro.txt").read_bytes() == b"one\n"


def test_list_form_edit_invalidates_the_read_memo(workspace):
    """The read memo keys on the tool NAME plus project/path, so an `edits` call (no `old`/`new`
    args at all) must still invalidate an earlier read of that file."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from tools.fs_tools import _DEFAULT_READ_LINES, _memoized_read

    read = {"name": "read_file", "args": {"project": "a", "path": "m.py"}, "id": "r1"}
    edit = {
        "name": "edit_file",
        "args": {"project": "a", "path": "m.py", "edits": [{"old": "x", "new": "y"}]},
        "id": "e1",
    }
    read_turn = [
        HumanMessage(content="go"),
        AIMessage(content="", tool_calls=[read]),
        ToolMessage(content="x\n", tool_call_id="r1"),
    ]
    edited_turn = [
        *read_turn,
        AIMessage(content="", tool_calls=[edit]),
        ToolMessage(content="Edited m.py (1 edits).", tool_call_id="e1"),
    ]

    assert _memoized_read({"messages": read_turn}, "a", "m.py", 1, _DEFAULT_READ_LINES, False) == "x\n"
    assert _memoized_read({"messages": edited_turn}, "a", "m.py", 1, _DEFAULT_READ_LINES, False) is None


# ── search_files: several queries in one call (#5098) ────────────────────────


@pytest.fixture
def multi_search(workspace):
    _, a, _ = workspace
    (a / "handlers.py").write_text("def foo_handler():\n    pass\n\ndef bar():\n    return ALPHA\n")
    (a / "notes.md").write_text("ALPHA one\nBETA two\nALPHA three\n")
    return _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))["search_files"]


def _sections(out: str) -> dict[str, str]:
    """Split a multi-query result into {query: section body}, preserving order."""
    sections: dict[str, str] = {}
    for chunk in ("\n" + out).split("\n## ")[1:]:
        head, _, body = chunk.partition("\n")
        sections[head] = body.rstrip("\n")
    return sections


def test_search_files_queries_render_one_section_per_query_in_input_order(multi_search):
    queries = ["BETA", "zzz-absent", "ALPHA"]

    out = multi_search.invoke({"project": "a", "queries": queries, "context_lines": 1})

    sections = _sections(out)
    assert list(sections) == queries
    assert out.startswith("## BETA\n")
    for q in queries:
        assert sections[q] == multi_search.invoke({"project": "a", "query": q, "context_lines": 1})
    assert sections["zzz-absent"].startswith("(no matches")
    assert "output cap reached" not in out


def test_search_files_queries_honour_path_and_regex_per_query(multi_search):
    queries = [r"def \w+_handler\(", r"^ALPHA \w+$", "(unclosed"]

    out = multi_search.invoke({"project": "a", "queries": queries, "regex": True})

    sections = _sections(out)
    assert list(sections) == queries
    assert sections[queries[0]] == "handlers.py:1: def foo_handler():"
    assert sections[queries[1]] == "notes.md:1: ALPHA one\nnotes.md:3: ALPHA three"
    # One bad pattern is that section's error, not the whole call's.
    assert sections[queries[2]].startswith("Error: bad regex")
    # Literal by default: the same strings are not patterns without regex=true.
    literal = _sections(multi_search.invoke({"project": "a", "queries": queries[:2]}))
    assert all(body.startswith("(no matches") for body in literal.values())
    # `path` scopes every query.
    scoped = _sections(multi_search.invoke({"project": "a", "queries": ["ALPHA", "BETA"], "path": "notes.md"}))
    assert "handlers.py" not in scoped["ALPHA"] and scoped["BETA"] == "notes.md:2: BETA two"


def test_search_files_queries_share_one_total_output_cap(workspace):
    from tools.fs_tools import _MAX_SEARCH_OUTPUT_LINES

    _, a, _ = workspace
    for name in ("AAA", "BBB", "CCC", "DDD"):
        (a / f"{name}.txt").write_text(f"{name}\n" * 150)
    search = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))["search_files"]

    out = search.invoke({"project": "a", "queries": ["AAA", "BBB", "CCC", "DDD"]})

    lines = out.split("\n")
    assert lines[-1] == "… (output cap reached after query 3 of 4; narrow the queries or split the call)"
    assert len(lines) == _MAX_SEARCH_OUTPUT_LINES + 1  # cut at a line boundary, plus the marker
    assert list(_sections("\n".join(lines[:-1]))) == ["AAA", "BBB", "CCC"]
    assert "AAA.txt:150:" in out and "BBB.txt:150:" in out  # earlier sections are whole
    assert "CCC.txt:1:" in out and "CCC.txt:150:" not in out and "DDD.txt" not in out


def test_search_files_queries_cap_never_ends_on_a_bare_heading(workspace, monkeypatch):
    import tools.fs_tools as fs_tools

    _, a, _ = workspace
    (a / "AAA.txt").write_text("AAA\n" * 3)
    (a / "BBB.txt").write_text("BBB\n" * 3)
    search = _tools(_Cfg(filesystem_projects=[{"name": "a", "path": str(a)}]))["search_files"]
    # "## AAA" + 3 hits + blank + "## BBB" = 6 lines: the cut lands right on BBB's heading.
    monkeypatch.setattr(fs_tools, "_MAX_SEARCH_OUTPUT_LINES", 6)

    out = search.invoke({"project": "a", "queries": ["AAA", "BBB", "CCC"]})

    assert out.split("\n") == [
        "## AAA",
        "AAA.txt:1: AAA",
        "AAA.txt:2: AAA",
        "AAA.txt:3: AAA",
        "… (output cap reached after query 1 of 3; narrow the queries or split the call)",
    ]


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"query": "ALPHA", "queries": ["BETA"]}, "Error: pass either query or queries, not both."),
        ({}, "Error: pass query or a non-empty queries list."),
        ({"query": "", "queries": []}, "Error: pass query or a non-empty queries list."),
        ({"queries": [f"q{i}" for i in range(9)]}, "Error: at most 8 queries per call."),
        ({"queries": ["ALPHA", "", "BETA"]}, "Error: query 2 of 3 is empty."),
        ({"queries": ["ALPHA", "BETA", " \t"]}, "Error: query 3 of 3 is empty."),
    ],
)
def test_search_files_query_form_errors(multi_search, args, error):
    assert multi_search.invoke({"project": "a", **args}) == error


def test_search_files_eight_queries_is_allowed_and_an_empty_list_falls_back_to_query(multi_search):
    out = multi_search.invoke({"project": "a", "queries": [f"q{i}" for i in range(8)]})
    assert list(_sections(out)) == [f"q{i}" for i in range(8)]

    single = multi_search.invoke({"project": "a", "query": "BETA", "queries": []})
    assert single == "notes.md:2: BETA two"


def test_search_files_description_mentions_queries(multi_search):
    assert "queries" in multi_search.description


# ── run_command output compaction (#5784) ─────────────────────────────────────


def _compact_tools(a, **over):
    return _tools(
        _Cfg(
            filesystem_projects=[{"name": "a", "path": str(a)}],
            filesystem_allow_run=True,
            filesystem_run_requires_approval=False,
            filesystem_compact_command_output_threshold=over.pop("threshold", 500),
            **over,
        )
    )


def _noisy_script(project_dir, *, exit_code: int = 0, lines: int = 400) -> str:
    """A script printing ANSI-coloured, repeated progress lines; returns its command."""
    import sys

    (project_dir / "noisy.py").write_text(
        "import sys\n"
        "print('\\x1b[32mstarting\\x1b[0m')\n"
        f"for i in range({lines}):\n"
        "    print(f'\\x1b[33mdownloading chunk {i}\\x1b[0m')\n"
        "print('\\x1b[1mall done\\x1b[0m')\n"
        f"sys.exit({exit_code})\n"
    )
    return f'"{sys.executable}" noisy.py'


def _expected_today(body: str, code: int) -> str:
    return body[:50_000] + (f"\n(exit {code})" if code else "")


@pytest.fixture
def spill_dir(tmp_path, monkeypatch):
    d = tmp_path / "spills"
    monkeypatch.setattr("tools.command_output._spill_dir", lambda: d)
    return d


def _raw_output(project_dir, command: str) -> str:
    """The same command's body as today's run_command builds it (compaction off)."""
    t = _compact_tools(project_dir, filesystem_compact_command_output=False)
    return asyncio.run(t["run_command"].ainvoke({"project": "a", "command": command}))


def test_run_command_compacts_long_successful_output_and_spills_it(workspace, spill_dir):
    _, a, _ = workspace
    cmd = _noisy_script(a)
    raw = _raw_output(a, cmd)
    assert "\x1b[" in raw and len(raw) > 500
    out = asyncio.run(_compact_tools(a)["run_command"].ainvoke({"project": "a", "command": cmd}))
    assert "\x1b" not in out
    assert "repeated 400 times" in out
    assert len(out) < len(raw)
    spills = list(spill_dir.glob("cmd-*.txt"))
    assert len(spills) == 1
    assert str(spills[0].resolve()) in out  # the marker names the spill file
    assert spills[0].read_bytes() == raw.encode("utf-8")  # full original output, byte-for-byte


def test_run_command_never_compacts_a_failing_command(workspace, spill_dir):
    _, a, _ = workspace
    cmd = _noisy_script(a, exit_code=1)
    out = asyncio.run(_compact_tools(a)["run_command"].ainvoke({"project": "a", "command": cmd}))
    assert out.endswith("\n(exit 1)")
    assert "\x1b[33mdownloading chunk 399" in out  # uncompacted, ANSI intact
    assert out == _raw_output(a, cmd)
    assert not spill_dir.exists() or not list(spill_dir.iterdir())


def test_run_command_short_output_is_unchanged(workspace, spill_dir):
    _, a, _ = workspace
    cmd = _noisy_script(a, lines=3)
    raw = _raw_output(a, cmd)
    out = asyncio.run(_compact_tools(a, threshold=8000)["run_command"].ainvoke({"project": "a", "command": cmd}))
    assert out == raw and "\x1b[" in out
    assert not spill_dir.exists() or not list(spill_dir.iterdir())


def test_run_command_compaction_disabled_is_unchanged(workspace, spill_dir):
    _, a, _ = workspace
    cmd = _noisy_script(a)
    t = _compact_tools(a, filesystem_compact_command_output=False)
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": cmd}))
    assert "\x1b[33mdownloading chunk 399" in out and "repeated" not in out
    assert out == _expected_today(out, 0)
    assert not spill_dir.exists() or not list(spill_dir.iterdir())


def test_run_command_spill_failure_returns_uncompacted_output(workspace, monkeypatch):
    _, a, _ = workspace
    cmd = _noisy_script(a)
    raw = _raw_output(a, cmd)

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("tools.command_output.write_spill", boom)
    out = asyncio.run(_compact_tools(a)["run_command"].ainvoke({"project": "a", "command": cmd}))
    assert out == raw


def test_run_command_compaction_tolerates_old_config_objects(workspace, spill_dir):
    """A config without the #5784 fields defaults to compaction ON at 8000 chars."""
    _, a, _ = workspace

    @dataclass
    class _OldCfg:
        filesystem_enabled: bool = True
        filesystem_allow_run: bool = True
        filesystem_run_requires_approval: bool = False
        filesystem_projects: list = field(default_factory=list)

    cmd = _noisy_script(a, lines=3)
    t = _tools(_OldCfg(filesystem_projects=[{"name": "a", "path": str(a)}]))
    out = asyncio.run(t["run_command"].ainvoke({"project": "a", "command": cmd}))
    assert "starting" in out and "\x1b[" in out  # short output: unchanged


# ── write_requires_approval (#6070) ───────────────────────────────────────────


def _write_gated_tools(a, gated=True):
    return _tools(
        _Cfg(
            filesystem_write_requires_approval=gated,
            filesystem_projects=[{"name": "a", "path": str(a), "write": True}],
        )
    )


def _record_interrupt(monkeypatch, answer):
    import langgraph.types

    seen: list[dict] = []

    def fake(payload):
        seen.append(payload)
        return answer

    monkeypatch.setattr(langgraph.types, "interrupt", fake)
    return seen


def _no_interrupt(monkeypatch):
    import langgraph.types

    def fake(payload):
        raise AssertionError(f"unexpected approval card: {payload}")

    monkeypatch.setattr(langgraph.types, "interrupt", fake)


def test_write_file_overwrite_asks_and_decline_keeps_content(workspace, monkeypatch):
    _, a, _ = workspace
    seen = _record_interrupt(monkeypatch, "denied")
    t = _write_gated_tools(a)
    out = t["write_file"].invoke({"project": "a", "path": "README.md", "content": ""})
    assert len(seen) == 1
    assert seen[0]["kind"] == "approval"
    assert seen[0]["detail"] == "README.md" and seen[0]["project"] == "a"
    assert "declined by the operator" in out and "Do not retry" in out
    assert (a / "README.md").read_text() == "# A"


def test_write_file_overwrite_approved_writes(workspace, monkeypatch):
    _, a, _ = workspace
    seen = _record_interrupt(monkeypatch, "approve")
    out = _write_gated_tools(a)["write_file"].invoke({"project": "a", "path": "README.md", "content": "new"})
    assert len(seen) == 1
    assert out.startswith("Overwrote README.md")
    assert (a / "README.md").read_text() == "new"


def test_write_file_new_path_never_asks(workspace, monkeypatch):
    _, a, _ = workspace
    _no_interrupt(monkeypatch)
    out = _write_gated_tools(a)["write_file"].invoke({"project": "a", "path": "sub/new.txt", "content": "hi"})
    assert out.startswith("Created sub/new.txt")
    assert (a / "sub" / "new.txt").read_text() == "hi"


def test_edit_file_asks_decline_keeps_file(workspace, monkeypatch):
    _, a, _ = workspace
    seen = _record_interrupt(monkeypatch, "denied")
    out = _write_gated_tools(a)["edit_file"].invoke({"project": "a", "path": "README.md", "old": "# A", "new": "# B"})
    assert len(seen) == 1 and seen[0]["kind"] == "approval"
    assert "declined by the operator" in out
    assert (a / "README.md").read_text() == "# A"


def test_edit_file_approved_applies(workspace, monkeypatch):
    _, a, _ = workspace
    seen = _record_interrupt(monkeypatch, {"approved": True})
    out = _write_gated_tools(a)["edit_file"].invoke({"project": "a", "path": "README.md", "old": "# A", "new": "# B"})
    assert len(seen) == 1
    assert out == "Edited README.md."
    assert (a / "README.md").read_text() == "# B"


def test_edit_file_reapplies_on_text_changed_during_pause(workspace, monkeypatch):
    """A change made while the card is open is kept: the edit re-reads under the lock after
    approval, and an `old` that no longer matches returns the normal error."""
    import langgraph.types

    _, a, _ = workspace
    readme = a / "README.md"
    readme.write_text("# A\n# Z")

    def fake(payload):
        readme.write_text("# A changed\n# Z")
        return "approve"

    monkeypatch.setattr(langgraph.types, "interrupt", fake)
    t = _write_gated_tools(a)
    out = t["edit_file"].invoke({"project": "a", "path": "README.md", "old": "# Z", "new": "# Y"})
    assert out == "Edited README.md."
    assert readme.read_text() == "# A changed\n# Y"

    def fake_gone(payload):
        readme.write_text("rewritten")
        return "approve"

    monkeypatch.setattr(langgraph.types, "interrupt", fake_gone)
    out = t["edit_file"].invoke({"project": "a", "path": "README.md", "old": "# Y", "new": "# X"})
    assert out == "Error: `old` not found in README.md."
    assert readme.read_text() == "rewritten"


@pytest.mark.parametrize(
    "args, expected",
    [
        ({"old": "nope", "new": "x"}, "Error: `old` not found in README.md."),
        ({"old": "# A", "new": "# A"}, "Error: `old` and `new` are identical — nothing to change."),
        ({"old": "", "new": ""}, "Error: pass old/new or a non-empty edits list."),
        ({"edits": [{"old": "nope", "new": "x"}]}, "Error: edit 1 of 1: old=nope… not found"),
    ],
)
def test_edit_file_errors_never_ask(workspace, monkeypatch, args, expected):
    _, a, _ = workspace
    _no_interrupt(monkeypatch)
    out = _write_gated_tools(a)["edit_file"].invoke({"project": "a", "path": "README.md", **args})
    assert out == expected
    assert (a / "README.md").read_text() == "# A"


def test_edit_file_missing_file_never_asks(workspace, monkeypatch):
    _, a, _ = workspace
    _no_interrupt(monkeypatch)
    out = _write_gated_tools(a)["edit_file"].invoke({"project": "a", "path": "gone.md", "old": "a", "new": "b"})
    assert out == "Error: no such file: gone.md"


def test_write_and_edit_do_not_ask_when_setting_off(workspace, monkeypatch):
    _, a, _ = workspace
    _no_interrupt(monkeypatch)
    t = _write_gated_tools(a, gated=False)
    assert t["write_file"].invoke({"project": "a", "path": "README.md", "content": "x"}).startswith("Overwrote")
    assert t["edit_file"].invoke({"project": "a", "path": "README.md", "old": "x", "new": "y"}) == "Edited README.md."
    assert (a / "README.md").read_text() == "y"


def test_write_gate_skipped_under_bypass(workspace, monkeypatch):
    from graph.middleware.request_context import request_metadata_scope

    _, a, _ = workspace
    _no_interrupt(monkeypatch)
    t = _write_gated_tools(a)
    with request_metadata_scope({"bypass_permissions": True}):
        out = t["edit_file"].invoke({"project": "a", "path": "README.md", "old": "# A", "new": "# B"})
    assert out == "Edited README.md."


def test_write_gate_refuses_a_caller_that_cannot_approve(workspace, monkeypatch):
    from graph.middleware.request_context import request_metadata_scope

    _, a, _ = workspace
    _no_interrupt(monkeypatch)
    t = _write_gated_tools(a)
    with request_metadata_scope({"bypass_permissions": True}, may_approve=False):
        out = t["write_file"].invoke({"project": "a", "path": "README.md", "content": ""})
    assert "this caller can't give it" in out
    assert (a / "README.md").read_text() == "# A"
