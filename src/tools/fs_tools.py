"""Fenced multi-project filesystem toolset (ADR 0007 — operator primitives).

Generic, opt-in, OFF by default. Gives the agent read / write / list / search +
fenced command execution over a **registry of project directories** — every
path is joined to a managed project root and re-resolved, so nothing can escape
the fence. This is the raw capability a forked operator agent (e.g. "Roxy")
composes into a multi-project manager; the template ships only the inert
primitive — no operator persona, no domain coupling.

Security (ADR 0007 §4):
- Every path resolves under a registry project's root; ``..``/symlink escapes are
  refused (``Path.resolve`` then containment check).
- ``write_file`` / ``edit_file`` require the project's ``write: true`` (a monitor
  fork runs every project read-only).
- ``delete_file`` adds the third Cowork mount mode (ADR 0083 D5): refused when
  ``write: false`` OR ``no_delete: true``, and otherwise HITL-approved unless the operator
  turned ``filesystem.delete_requires_approval`` off. The per-turn ``/bypass`` can't skip it.
- ``run_command`` is the dual-use power tool (like ``execute_code``): fenced
  ``cwd``, but arbitrary argv — gated behind ``filesystem.allow_run``.
- Returns clean error strings (never raises into the runner); ``AuditMiddleware``
  records every call; given to subagents only when their allowlist names it.
"""

from __future__ import annotations

import base64
import logging
import os
import secrets
import shlex
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import regex as _regex  # aliased — search_files's own `regex: bool` PARAM shadows the bare name
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import ToolException, tool
from langgraph.prebuilt import InjectedState

from graph.multimodal import multimodal_tool_result
from tools import command_output as _command_output
from tools import turn_undo
from infra.proc import child_env, detached_kwargs, scrub_agent_env
from tools.fs_view import split_lines
from tools.run_auto_approve import compile_auto_approve, match_auto_approve
from tools.session import _session_id_from
from tools.shell import cmd_command_line
from tools.shell import run_command as _shell_run

log = logging.getLogger("protoagent.fs")

_MAX_READ_CHARS = 50_000
_DEFAULT_READ_LINES = 1000  # ~_MAX_READ_CHARS worth of typical 40-60 char source lines
# Image extensions `view_image` accepts → their `image/*` mime. `read_file` also consults
# this map to bounce an image path to `view_image` instead of returning decode garbage.
_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
# Ceiling on the on-disk size `view_image` will hand to `multimodal_tool_result`.
# That helper reads and base64-encodes the whole file into memory BEFORE `fit_image`
# gets to downscale it, so a huge or misnamed file (a video renamed `.png`) would
# balloon memory first. Refuse it from `stat()` instead. 40 MB is well above any real
# screenshot/photo (`image_limits.MAX_DECODE_PIXELS` already caps a small file that
# declares a giant canvas, the opposite failure).
_MAX_IMAGE_SOURCE_BYTES = 40 * 1024 * 1024
_MAX_LIST = 400
_MAX_MATCHES = 200
_MAX_CONTEXT_LINES = 20  # clamp on search_files(context_lines=…) — a runaway value shouldn't blow the result budget
# search_files(regex=true)'s `query` is model-supplied; stdlib `re` has no match
# timeout, and a catastrophic-backtracking pattern can hang for a caller-controlled
# amount of time regardless of how short the input is (verified: ~30 adversarial
# chars already took 70s, unbounded beyond that — capping input LENGTH doesn't help,
# the blowup happens well within any reasonable cap). `regex` (already a transitive
# dep via tiktoken, promoted to direct) is API-compatible and honors `timeout=`.
_REGEX_MATCH_TIMEOUT_S = 2.0
# A hard cap on TOTAL rendered lines (matches + context), independent of _MAX_MATCHES —
# 200 matches at context_lines=20 would otherwise emit up to 200*41 lines (~40x the old
# tool's ~200-line worst case), since _MAX_MATCHES bounds match COUNT, not output size.
_MAX_SEARCH_OUTPUT_LINES = 400
# search_files(queries=[…]) runs this many patterns per call at most (#5098); the combined
# output shares the ONE _MAX_SEARCH_OUTPUT_LINES budget above, not one budget per query.
_MAX_SEARCH_QUERIES = 8

# What `search_files` walks past by default (#2541). Two different harms, one list:
# a compiled artifact dumped into the transcript is several KB of marshalled bytecode
# the model has to read around, and — worse, because it is silent — a `.pyc` can
# OUTLIVE the source it was built from, so a match there can cite code that no longer
# exists. Vendored/generated trees also duplicate every source hit.
#
# Deliberately the generated-tree set rather than a .gitignore reader: an ignore file
# hides deliberately-untracked *source* (local configs, scratch dirs) that an agent
# often does want to find. Kept tight for the same reason — `build/` and `target/` are
# out because they are real source directories in some repos. (The ripgrep fast path
# below DOES prune .gitignore/.ignore on top of this set, so a gitignored `target/` is
# skipped there regardless — but the Python-walk fallback keeps searching it, which is
# why it stays out of this list.) `.turbo` and `storybook-static` are added as pure
# generated caches: the #5097 report walked an 8.3 GB `.turbo/cache` here in 8.8 s.
_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        ".next",
        "coverage",
        ".turbo",
        "storybook-static",
    }
)
# `grep -I` sniffs a fixed prefix rather than the whole file; a NUL byte in it means
# "not text". Same heuristic, same failure mode (a NUL past the prefix reads as text).
_BINARY_SNIFF_BYTES = 8192


def _read_text_verbatim(path: Path) -> str:
    """Read a file's text WITHOUT universal-newline translation (#2586).

    Python's text mode rewrites ``\\r\\n`` → ``\\n`` on read and ``\\n`` → ``os.linesep`` on
    write. On Windows those two cancelled out for a CRLF file and silently corrupted an LF
    one: ``write_file`` turned every requested ``\\n`` into ``\\r\\n`` on disk, and
    ``read_file`` normalized it straight back — so an agent asked to write LF content and
    verify it read its own request back verbatim and reported PASS while the bytes on disk
    differed. Reading verbatim is what makes that verification mean something.
    """
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


class _ModeError(OSError):
    """The filesystem could not restore the requested permission bits."""


def _restore_mode(fd: int, mode: int) -> None:
    """Change only the open file, and detect filesystems that silently drop bits."""
    try:
        os.chmod(fd, mode)
        actual = stat.S_IMODE(os.fstat(fd).st_mode)
    except (OSError, NotImplementedError, AttributeError, TypeError, ValueError) as exc:
        raise _ModeError("Could not restore file permissions") from exc
    if actual != mode:
        raise _ModeError("The filesystem did not retain the requested file permissions")


def _write_text_verbatim(path: Path, text: str, *, dir_fd: int | None = None, restore_mode: int | None = None) -> None:
    """Write text exactly as given — no newline translation (see :func:`_read_text_verbatim`).

    ``newline=""`` is what keeps a requested ``\\n`` a ``0A`` byte on Windows instead of
    ``0D0A``. Content that genuinely wants CRLF still gets it: the string's own line endings
    are written through untouched.

    The write is also **atomic**: the bytes go to a temp file beside ``path``, are flushed and
    fsynced, and the temp is ``os.replace``-d over the target. A plain ``open("w")`` truncates
    first, so any reader in the window between truncate and write — a plugin tool running as a
    parallel tool call, or a read issued right after ``edit_file`` returned — saw a 0-byte file
    (reported as "not valid JSON: line 1 column 1"). Now a reader sees the old bytes or the new
    bytes, never an empty or half-written file. An existing file's permission bits are carried
    over unless a restore supplies explicit bits for the replacement before it becomes
    visible. A new file gets the same umask-derived mode ``open("w")`` would have given it. If
    anything fails, the temp is removed and the original is untouched.
    """
    existing_mode: int | None = None
    try:
        existing_mode = stat.S_IMODE(os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        pass
    # Stay below NAME_MAX even when the destination already fills it.
    tmp = path.with_name(f".protoagent-{secrets.token_hex(12)}.tmp")
    # 0o666 through os.open applies the process umask, exactly like open("w") on a new file —
    # mkstemp's 0o600 would quietly make every newly written file owner-only.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o666 if existing_mode is None and restore_mode is None else 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            if restore_mode is not None:
                _restore_mode(f.fileno(), restore_mode)
            elif existing_mode is not None and os.name != "nt":
                os.fchmod(f.fileno(), existing_mode)
            os.fsync(f.fileno())
        if existing_mode is not None and os.name == "nt":
            os.chmod(tmp, existing_mode)
        if dir_fd is None:
            _replace_with_retry(tmp, path)
        else:
            os.replace(tmp, path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _replace_with_retry(src: Path, dst: Path) -> None:
    """``os.replace`` — retried briefly on Windows, where a reader holding ``dst`` open
    without ``FILE_SHARE_DELETE`` (Python's default) makes the rename fail with
    ``PermissionError`` for the moment that read lasts. POSIX renames over open files."""
    attempts = 10 if os.name == "nt" else 1
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.02 * (i + 1))


def _to_crlf(text: str) -> str:
    """``text`` with every line ending as CRLF, for matching inside a CRLF file.

    Now that reads are verbatim, a CRLF file's text contains ``\\r\\n`` while a model's ``old``
    almost always uses bare ``\\n``. Without this the edit would simply not match; and
    normalizing the whole FILE to make it match would rewrite every line ending in it as a side
    effect of a one-line edit. So the needle moves to the file's convention instead.
    """
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


_ECHO_CHARS = 80


def _echo_line(text: str) -> str:
    """One source line for ``show_code``'s self-check echo: trimmed, ≤ 80 chars, in backticks."""
    t = text.strip()
    if not t:
        return "(blank line)"
    if len(t) > _ECHO_CHARS:
        t = t[: _ECHO_CHARS - 1] + "…"
    t = t.replace("`", "'")
    return f"`{t}`"


def _is_probably_binary(path: Path) -> bool:
    """`grep -I` semantics — a NUL byte in the first chunk means 'not text'.

    Raises ``OSError`` for a file that can't be opened, so the caller can count it
    as unreadable rather than silently filing it under "binary".
    """
    with path.open("rb") as fh:
        return b"\x00" in fh.read(_BINARY_SNIFF_BYTES)


def _walk_searchable(base: Path, *, prune: bool = True) -> tuple[list[Path], bool, int]:
    """Files under `base` worth grepping, whether anything was pruned, and how many
    directories could not be listed.

    Prunes with ``os.walk``'s in-place ``dirnames`` rather than filtering ``rglob``
    output, so a `node_modules` is never DESCENDED into — the cost of the old version
    was paid walking the tree, not just printing it. Sorted for a stable result order,
    which ``rglob`` never promised. ``prune=False`` (include_generated) walks
    everything. A directory that can't be listed (PermissionError / OSError) is
    skipped and counted via ``onerror`` instead of aborting the whole search.
    """
    files: list[Path] = []
    skipped = False
    unreadable = 0

    def _count(_exc: OSError) -> None:
        nonlocal unreadable
        unreadable += 1

    for dirpath, dirnames, filenames in os.walk(base, onerror=_count):
        keep = [d for d in dirnames if d not in _SKIP_DIRS] if prune else list(dirnames)
        skipped = skipped or len(keep) != len(dirnames)
        dirnames[:] = sorted(keep)
        files.extend(Path(dirpath) / name for name in sorted(filenames))
    return files, skipped, unreadable


# ── ripgrep fast path for search_files (#5097) ───────────────────────────────────
# The Python walk above is pruned ONLY by `_SKIP_DIRS`; it never reads .gitignore, so on
# a pnpm/turbo repo it descended into an 8.3 GB gitignored `.turbo/cache` (8.8 s where
# `rg` took 0.12 s), and agents fell back to grepping through `run_command`, losing the
# `file:line` contract. When `rg` is on PATH a LITERAL, default-pruning directory search
# is handed to it: rg honours .gitignore/.ignore (a gitignored cache is never descended
# into) on top of the `_SKIP_DIRS` globs, and its output is parsed back into the exact
# `file:line` blocks the Python walk emits, in the same order (`_oswalk_sort_key`).
# Anything rg can't reproduce with the same meaning falls back to the Python walk:
# `regex=True` (Rust-regex ≠ the `regex` module, and the catastrophic-backtracking
# timeout is a Python guarantee), `include_generated=true` (must reach ignored trees,
# which only the unpruned walk does), and rg missing / too old / erroring / timing out —
# which includes any unreadable path, since rg reports that as an error exit, handing the
# "(skipped N unreadable paths)" disclosure back to the Python walk.
#
# rg's field separators are overridden to rare control chars so a path containing a ':'
# or '-' still parses unambiguously; the hits render back with the standard ':'/'-'
# grep markers.
_RG_MATCH_SEP = "\x1f"
_RG_CONTEXT_SEP = "\x1e"


def _ripgrep_exe() -> str | None:
    """Absolute path to ``rg`` on PATH, or None. The seam tests patch (by clearing PATH)."""
    return shutil.which("rg")


def _oswalk_sort_key(rel: str) -> tuple[list[str], str]:
    """Order a POSIX relpath the way :func:`_walk_searchable`'s ``os.walk`` does — a
    directory's own files before any subdirectory's files, each level name-sorted — so the
    ripgrep path and the Python-walk fallback return hits in the SAME stable order."""
    parts = rel.split("/")
    return parts[:-1], parts[-1]


def _parse_ripgrep_line(raw: str) -> tuple[str, int, bool, str] | None:
    """One rg output line → ``(rel, lineno, is_match, text)``, or None for a line that is
    not a hit (a ``--`` block separator, or anything unparseable). ``rel`` is POSIX and
    relative to the search root; block separators are regenerated by the renderer.

    rg's records are split on bare ``\\n`` by the caller (NOT Python universal newlines,
    which would turn a lone ``\\r`` of real content into a record break). A trailing ``\\r``
    is the source line's CRLF ending — dropped here exactly as ``split_lines`` drops it, so a
    CRLF file's context line carries no stray ``\\r`` (#2586); an interior lone ``\\r`` stays."""
    if raw.endswith("\r"):
        raw = raw[:-1]
    if _RG_MATCH_SEP in raw:
        is_match, sep = True, _RG_MATCH_SEP
    elif _RG_CONTEXT_SEP in raw:
        is_match, sep = False, _RG_CONTEXT_SEP
    else:
        return None
    path_str, _, rest = raw.partition(sep)
    lineno_str, _, text = rest.partition(sep)
    if not lineno_str.isdigit():
        return None
    rel = path_str.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    return rel, int(lineno_str), is_match, text


def _render_ripgrep_hits(entries: list[tuple[str, int, bool, str]], context_lines: int) -> str:
    """Render parsed rg hits into the same grep-style blocks the Python walk emits:
    ``rel:line: match`` (match text stripped) and ``rel-line- context`` (context text
    kept), ``--`` between non-adjacent blocks, with both caps (`_MAX_MATCHES` and
    `_MAX_SEARCH_OUTPUT_LINES`) applied in walk order — mirrors search_files' own loop."""
    blocks: list[str] = []
    n_matches = 0
    rendered_lines = 0
    prev_rel: str | None = None
    prev_lineno = 0
    for rel, lineno, is_match, text in entries:
        if context_lines and blocks and (rel != prev_rel or lineno != prev_lineno + 1):
            blocks.append("--")
            rendered_lines += 1
        if is_match:
            blocks.append(f"{rel}:{lineno}: {text.strip()[:200]}")
            n_matches += 1
        else:
            blocks.append(f"{rel}-{lineno}- {text[:200]}")
        rendered_lines += 1
        prev_rel, prev_lineno = rel, lineno
        if n_matches >= _MAX_MATCHES or rendered_lines >= _MAX_SEARCH_OUTPUT_LINES:
            return "\n".join(blocks) + "\n… (more matches or output; narrow the search or lower context_lines)"
    return "\n".join(blocks)


def _ripgrep_search(query: str, root: Path, base: Path, context_lines: int) -> str | None:
    """Run search_files' literal directory search through ripgrep. Returns the final
    tool-result string, or None to fall back to the Python walk (rg missing / erroring /
    timing out, which includes any path rg could not read)."""
    rg = _ripgrep_exe()
    if rg is None:
        return None
    try:
        rel_search = base.relative_to(root).as_posix()
    except ValueError:
        return None
    argv = [
        rg,
        "--line-number",
        "--no-heading",
        "--with-filename",
        "--color=never",
        "--hidden",  # the Python walk searches dotfiles too; .gitignore + the globs still prune
        "--fixed-strings",
        "--max-count",
        str(_MAX_MATCHES),
        "--field-match-separator",
        _RG_MATCH_SEP,
        "--field-context-separator",
        _RG_CONTEXT_SEP,
    ]
    if context_lines:
        argv += ["--context", str(context_lines)]
    for name in sorted(_SKIP_DIRS):
        argv += ["--glob", f"!{name}"]  # exclude by name at any depth, like a .gitignore entry
    argv += ["--", query, rel_search]
    # rg loads implicit flags from RIPGREP_CONFIG_PATH; clear it so output format and
    # pruning are exactly what this argv asks for, not whatever the host configured.
    env = dict(os.environ)
    env.pop("RIPGREP_CONFIG_PATH", None)
    try:
        # Bytes, not text=: Python text mode translates a lone ``\r`` of real content into a
        # record break, so decode ourselves and split on bare ``\n`` (rg's record separator).
        proc = subprocess.run(
            argv,
            cwd=str(root),
            env=env,
            capture_output=True,
            timeout=_REGEX_MATCH_TIMEOUT_S,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    # rg exit codes: 0 = matches, 1 = no matches (both error-free), 2 = an error occurred
    # (a bad glob, OR a path it could not read). On 1 we answer directly; on 2 (or any
    # other) we fall back to the Python walk, which re-runs the search AND owns the
    # "(skipped N unreadable paths)" disclosure rg can't give us line-for-line.
    if proc.returncode == 1:
        return (
            "(no matches; binary files and generated dirs were skipped — retry with "
            "include_generated=true to search those too)"
        )
    if proc.returncode != 0:
        return None
    stdout = proc.stdout.decode("utf-8", "replace")
    entries = [e for e in (_parse_ripgrep_line(ln) for ln in stdout.split("\n")) if e is not None]
    if not entries:
        return None  # rc=0 yet nothing parsed — degrade to the Python walk rather than ""
    entries.sort(key=lambda e: (_oswalk_sort_key(e[0]), e[1]))
    return _render_ripgrep_hits(entries, context_lines)


_SHELLS = ("default", "cmd", "powershell", "sh")


def _encoded_powershell(command: str) -> str:
    """Base64(UTF-16LE) payload for PowerShell's ``-EncodedCommand``.

    The encoded form carries the command byte-exact through the process
    boundary — no cmd-style re-quoting, and non-ASCII (café / 日本語) survives
    (#2518). The preamble forces UTF-8 output so stdout decodes cleanly off
    the pipe instead of arriving in the OEM code page.
    """
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;$OutputEncoding=[System.Text.Encoding]::UTF8;" + command
    )
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _platform_shell_argv(
    command: str, shell: str = "default", *, windows: bool | None = None
) -> tuple[list[str] | str, str]:
    """Resolve ``(argv, runner)`` for ``command`` under an explicit shell grammar.

    ``argv`` is a list, except for cmd.exe: there it is the finished command-line STRING
    (:func:`tools.shell.cmd_command_line`), because an argv list gets re-quoted in a way
    cmd.exe can't read and a quoted path in ``command`` breaks (#3802).

    ``runner`` is the human-readable executable+wrapper chain. It goes into the
    approval dialog so the operator sees what will actually execute (#2518) —
    showing only the inner command hid that Windows always meant ``cmd.exe``,
    letting an approved PowerShell command fail in a shell the operator never saw.
    Raises ``ValueError`` for an unknown or platform-impossible selection.
    """
    if windows is None:
        windows = os.name == "nt"
    if shell not in _SHELLS:
        raise ValueError(f"unknown shell {shell!r} — use one of: {', '.join(_SHELLS)}")
    if shell == "default":
        shell = "cmd" if windows else "sh"
    if shell == "cmd":
        if not windows:
            raise ValueError("shell='cmd' is Windows-only — use 'sh' or 'powershell'.")
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return cmd_command_line(command, comspec), f"{comspec} /d /s /c"
    if shell == "sh":
        if windows:
            raise ValueError("shell='sh' is not available on Windows — use 'cmd' or 'powershell'.")
        return ["/bin/sh", "-c", command], "/bin/sh -c"
    # powershell: Windows PowerShell on Windows, pwsh (PowerShell 7+) elsewhere.
    exe = "powershell.exe" if windows else "pwsh"
    return (
        [exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", _encoded_powershell(command)],
        f"{exe} -NoProfile -NonInteractive -EncodedCommand <the command above, UTF-16LE Base64>",
    )


# ── in-place edits are serialised per file (#3400) ───────────────────────────────────
# `edit_file` is a read-modify-write, and the harness runs independent tool calls in
# PARALLEL. Two edits to one file both read the ORIGINAL text, each applies its own
# replacement to that snapshot, and the second write wins — silently discarding the
# first while BOTH return "Edited". The uniqueness and not-found guards don't help:
# they ran against a snapshot that was still current when checked. Non-overlapping
# edits are the worst case, because they are exactly what a model expects to be safe
# to parallelise; the reported incident ended with the agent telling its operator a
# claim had been removed from a CV while it was still in the file.
#
# Keyed by resolved path, so edits to DIFFERENT files still run concurrently. The
# guarantee is per-process: another process (an editor, a coder in a worktree) writing
# the same file is unchanged by this, and unchanged from today.
_EDIT_LOCKS: dict[str, threading.Lock] = {}
_EDIT_LOCKS_GUARD = threading.Lock()


def _edit_lock(target: Path) -> threading.Lock:
    """The lock guarding in-place edits of ``target``. Created on first use and kept —
    a Lock is tiny, and an agent's edited-file set is bounded by the work it does."""
    key = str(target)
    with _EDIT_LOCKS_GUARD:
        lock = _EDIT_LOCKS.get(key)
        if lock is None:
            lock = _EDIT_LOCKS[key] = threading.Lock()
        return lock


@dataclass
class Project:
    name: str
    root: Path
    write: bool = False
    # Three fence modes match the Cowork local-VM mount modes (ADR 0083 D5, #2012):
    #   write:false                 → read-only
    #   write:true,  no_delete:false → read-write
    #   write:true,  no_delete:true  → read-write-no-delete (create/edit, never delete)
    # ``no_delete`` only bites on ``delete_file``; a read-only project already refuses it.
    no_delete: bool = False
    # Only the agent's OWN synthesized default workspace sets this: the
    # tools created that folder, so they may create it again if it's deleted mid-session
    # (#3643 review). A configured / onboarded root NEVER does — a vanished checkout must
    # stay missing rather than be mkdir'd back as an empty directory.
    recreate_root: bool = False


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:  # unreadable mount / permission — as good as gone for the fence
        return False


def _missing_root_message(project: str, root: Path) -> str:
    """What a fs tool returns for a project whose folder is gone (#3643): names the
    project and path, and tells the model to say so rather than route around the fence."""
    return (
        f"project {project!r}'s folder is missing: {root} — it was deleted, moved, or not cloned yet, "
        "so its files are unavailable right now (other projects are unaffected). Tell the operator; "
        "don't work around it with execute_code or run_command. It becomes available again, in this "
        "same session, as soon as the folder exists."
    )


def _recreate_default_workspace(root: Path) -> bool:
    """Re-create the implicit default workspace at ``root``; True when it's a directory again.

    Goes through ``workspace_dir(create=True)`` (the same creator the build uses) and only
    when that IS ``root`` — so it can never mkdir anything but the agent's own workspace."""
    try:
        from infra.paths import workspace_dir

        if workspace_dir().expanduser().resolve() != root:
            return False
        workspace_dir(create=True)
    except Exception:  # noqa: BLE001 — fall through to the "missing" answer
        log.warning("[fs] could not recreate the default workspace %s", root, exc_info=True)
        return False
    log.info("[fs] default workspace %s was deleted — recreated", root)
    return _is_dir(root)


class ProjectRegistry:
    """Resolve ``(project, relative_path)`` to an absolute path fenced under the
    project's root. The single chokepoint every fs tool goes through."""

    def __init__(self, projects: list[Project], missing: dict[str, Path] | None = None):
        self._by_name = {p.name: p for p in projects}
        # Registered projects whose root was not a directory when this registry was
        # built (#3643). NOT part of the fence — nothing resolves into them — but kept
        # by name so a call into one is answered "its folder is missing", not "unknown
        # project", and so ``_RegistryRef`` can notice the folder coming back.
        self._missing = {n: p for n, p in (missing or {}).items() if n not in self._by_name}

    def names(self) -> list[str]:
        return list(self._by_name)

    def get(self, name: str) -> Project | None:
        return self._by_name.get(name)

    def missing(self) -> dict[str, Path]:
        """``{name: configured root}`` for registered projects whose folder was missing at build."""
        return dict(self._missing)

    def any_missing_returned(self) -> bool:
        """True when a root that was missing at build is a directory again."""
        return any(_is_dir(p) for p in self._missing.values())

    def resolve(self, project: str, rel_path: str = ".") -> Path:
        """Resolve a workspace-relative path. Raises ValueError on unknown
        project, a project whose root folder is missing, or a path that escapes
        the fence. Does NOT require the target to exist (writes create new files)."""
        proj = self._by_name.get(project)
        if proj is None:
            if project in self._missing:
                raise ValueError(_missing_root_message(project, self._missing[project]))
            raise ValueError(f"unknown project {project!r}. Known: {', '.join(self._by_name) or '(none)'}")
        # Checked per call, not just at build: a root deleted mid-session must not stay
        # "resolvable" — a write would otherwise mkdir the vanished root back into being.
        if not _is_dir(proj.root) and not (proj.recreate_root and _recreate_default_workspace(proj.root)):
            raise ValueError(_missing_root_message(project, proj.root))
        rel = (rel_path or ".").strip()
        if rel.startswith("/") or rel.startswith("~"):
            raise ValueError("path must be relative to the project root")
        target = (proj.root / rel).resolve()
        if target != proj.root and proj.root not in target.parents:
            raise ValueError(f"path escapes project {project!r}: {rel_path!r}")
        return target


def _approved(decision) -> bool:
    """Whether the operator approved a gated command. Accepts the resume shapes
    the console may send: a bool, a string ("approve"/"approved"/"yes"/"ok"/…),
    or a dict ({approved: true} / {decision: "approve"}).

    Always False when the caller answering can't approve (a federation-tier caller): the
    tool body re-runs under the RESUMING turn, so this also covers a card someone else's
    turn parked."""
    from graph.middleware.request_context import caller_may_approve

    if not caller_may_approve():
        return False
    if isinstance(decision, bool):
        return decision
    if isinstance(decision, dict):
        if isinstance(decision.get("approved"), bool):
            return decision["approved"]
        decision = decision.get("decision") or decision.get("answer") or ""
    return str(decision).strip().lower() in {"approve", "approved", "yes", "y", "true", "ok"}


def _configured_entries(config, *, create: bool = False, quiet: bool = False) -> list[dict]:
    """The fence entries this config actually asks for — explicit
    ``filesystem.projects``, else the ADR 0095 ``projects:`` registry projected
    onto the fence with the implicit workspace where allowed. The warning path below reports
    against this same list, so a bad *explicit* entry is named here.

    Registry entries are NOT all visible here: ``fenced_projects`` drops the
    malformed ones (no name/path, duplicate name, relative path) before this
    ever sees them — which is why it does its own WARNING logging rather than
    deferring to the warning below."""
    entries = (
        config.effective_filesystem_projects(create=create, quiet=quiet)
        if hasattr(config, "effective_filesystem_projects")
        else (getattr(config, "filesystem_projects", []) or [])
    )
    return [e for e in entries or [] if isinstance(e, dict)]


def _is_windows() -> bool:
    """Seam for tests — the Windows-only launch rules below key on this."""
    return os.name == "nt"


def _strip_quotes(token: str) -> str:
    """Drop ONE pair of matching surrounding quotes. ``shlex.split(posix=False)`` keeps them,
    so ``"C:\\Program Files\\Zed\\zed.exe"`` would otherwise reach ``shutil.which`` quoted."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _split_editor_command(editor_command: str) -> list[str]:
    """Split ``filesystem.editor_command`` into argv tokens.

    POSIX: plain shlex. Windows: ``posix=False`` so backslashed paths survive, then the
    quotes it retains are stripped per token. Raises ``ValueError`` on an unbalanced quote.
    """
    if _is_windows():
        return [_strip_quotes(t) for t in shlex.split(editor_command, posix=False)]
    return shlex.split(editor_command)


# Windows runs .cmd/.bat launchers through cmd.exe, whose metacharacters (& | < > ^ %) in
# a managed-project file name would be interpreted — command injection via a file name.
_WINDOWS_BATCH_SUFFIXES = (".cmd", ".bat")


def _editor_argv(editor_command: str, target: Path, line: int | None = None) -> list[str]:
    """``argv`` that opens ``target`` (at ``line``) in the operator's editor.

    ``editor_command`` is operator config (``zed``, ``code -g``, ``cursor -g``), split
    with shlex. The target is appended as ONE argv element, ``<abs_path>[:<line>]`` — the
    ``path:line`` form Zed, VS Code ``-g`` and Cursor ``-g`` all accept. Nothing the model
    supplies ever becomes an argv element of its own: ``target`` is the fence-resolved
    absolute path, and ``line`` is an int. The absolute-path assertion is what rules out
    option injection — an absolute path can never start with ``-``.

    Raises ``ValueError`` on an empty/unparseable command or a non-absolute target.
    """
    try:
        base = _split_editor_command(editor_command)
    except ValueError as exc:
        raise ValueError(f"filesystem.editor_command is not a valid command line: {exc}") from exc
    if not base:
        raise ValueError("filesystem.editor_command is empty")
    if not target.is_absolute() or str(target).startswith("-"):
        raise ValueError(f"refusing a non-absolute editor target: {target}")
    arg = str(target) if line is None else f"{target}:{int(line)}"
    return [*base, arg]


# How long `open_in_editor` waits to see whether the editor CLI failed outright (bad
# flag, app missing). Editor CLIs (zed/code/cursor without --wait) hand off to the GUI
# and exit well inside this; one that is still running is simply left to it.
_EDITOR_LAUNCH_GRACE_S = 1.5


def _launch_editor(argv: list[str]) -> str | None:
    """Start the editor without blocking on it. ``None`` on success, else an error string.

    Detached (own session / process group) with stdio on DEVNULL, so the editor never
    holds the server's pipes and a server restart doesn't take the editor with it. A
    child still running after the grace window is reaped by a daemon thread so it can't
    linger as a zombie.

    The env is :func:`infra.proc.child_env`: an editor OUTLIVES the server, so a frozen
    build's ``_MEIPASS`` paths (``SSL_CERT_FILE`` → the bundled cacert) would dangle once
    the server exits — and the editor passes them to every process it starts (an ACP
    agent's httpx client then dies with ``FileNotFoundError`` at startup).
    """
    exe = shutil.which(argv[0])
    if exe is None:
        return f"Error: editor command {argv[0]!r} not found on PATH."
    if _is_windows() and exe.lower().endswith(_WINDOWS_BATCH_SUFFIXES):
        # e.g. VS Code's `code` is `code.cmd`. Popen would route it through cmd.exe, which
        # parses the file-name argument — refuse rather than try to escape cmd.exe quoting.
        return (
            f"Error: editor command {argv[0]!r} resolves to a batch launcher ({exe}), which Windows "
            "runs through cmd.exe — a file name could inject commands. Point "
            "filesystem.editor_command at the editor's real .exe instead, e.g. "
            '"C:\\Users\\<you>\\AppData\\Local\\Programs\\Microsoft VS Code\\Code.exe" -g'
        )
    try:
        proc = subprocess.Popen(
            [exe, *argv[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            env=child_env(),
            **detached_kwargs(),
        )
    except OSError as exc:
        return f"Error: failed to launch editor {argv[0]!r}: {exc}"
    try:
        rc = proc.wait(timeout=_EDITOR_LAUNCH_GRACE_S)
    except subprocess.TimeoutExpired:
        threading.Thread(target=proc.wait, name="open-in-editor-reap", daemon=True).start()
        return None
    if rc != 0:
        return f"Error: editor command {argv[0]!r} exited with status {rc}."
    return None


class EditorOpenError(Exception):
    """Why :func:`open_in_host_editor` refused or failed. ``code`` is a stable key the
    operator route maps to an HTTP status (``bad_path`` · ``denied`` · ``not_found`` ·
    ``not_a_file`` · ``bad_line`` · ``bad_command`` · ``launch_failed``); ``str(exc)`` is the
    human message, without an ``Error:`` prefix."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def host_editor_name(config) -> str:
    """The editor ``filesystem.editor_command`` names (its argv[0]), or ``""`` when there is
    none to use — unset, unparseable, or the filesystem primitive off. The ONE predicate the
    ``open_in_editor`` binding and ``/api/runtime/status`` ``editor_command_configured`` share."""
    if config is None or not getattr(config, "filesystem_enabled", False):
        return ""
    command = str(getattr(config, "filesystem_editor_command", "") or "").strip()
    try:
        return (_split_editor_command(command) or [""])[0]
    except ValueError:
        return ""


def open_in_host_editor(
    registry: ProjectRegistry,
    editor_command: str,
    project: str,
    path: str,
    line: int | None = None,
    *,
    deny_secrets: bool = False,
) -> Path:
    """Open a fenced project file (at ``line``) in the HOST's ``editor_command``.

    Shared by the ``open_in_editor`` tool and the console's ``POST /api/fs/open-in-editor``:
    the same ``registry.resolve`` fence, file checks and argv construction
    (:func:`_editor_argv`), launched detached (:func:`_launch_editor`). ``deny_secrets``
    refuses a secret-like name (``tools.fs_secrets``) BEFORE any existence check, on the
    requested name and the resolved target, like the code pane's routes. Returns the
    resolved target; raises :class:`EditorOpenError`."""
    try:
        target = registry.resolve(project, path)
    except ValueError as exc:
        raise EditorOpenError("bad_path", str(exc)) from exc
    if deny_secrets:
        from tools.fs_secrets import is_secret_path

        root = registry.get(project).root
        reason = is_secret_path(path) or is_secret_path(target.relative_to(root))
        if reason:
            raise EditorOpenError("denied", f"secret-like file: {reason}")
    if not target.exists():
        raise EditorOpenError("not_found", f"no such file: {path}")
    if not target.is_file():
        raise EditorOpenError("not_a_file", f"not a file: {path} (open_in_editor opens files, not directories).")
    if line is not None and line < 1:
        raise EditorOpenError("bad_line", f"`line` must be a positive line number (got {line!r} for {path}).")
    try:
        argv = _editor_argv(editor_command, target, line)
    except ValueError as exc:
        raise EditorOpenError("bad_command", str(exc)) from exc
    err = _launch_editor(argv)
    if err:
        raise EditorOpenError("launch_failed", err.removeprefix("Error: "))
    where = f"{path}:{line}" if line is not None else path
    log.info("[fs] open_in_editor %s/%s via %s", project, where, argv[0])
    return target


_warned_missing_projects: set[tuple[str, str]] = set()


def _registry_from_config(config, *, create: bool = True, quiet: bool = False) -> ProjectRegistry:
    projects: list[Project] = []
    missing: dict[str, Path] = {}
    entries = _configured_entries(config, create=create, quiet=quiet)
    # Only the synthesized workspace is tool-owned, even alongside registry entries.
    implicit_default = getattr(config, "filesystem_workspace_is_implicit", False)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        raw_path = str(entry.get("path") or "").strip()
        if not name or not raw_path:
            (log.debug if quiet else log.warning)("[fs] skipping project missing name/path: %r", entry)
            continue
        root = Path(raw_path).expanduser().resolve()
        recreate_root = bool(create and implicit_default and name == "workspace")
        if not _is_dir(root):
            # Skipped from the fence, NOT forgotten (#3643): the other projects keep
            # working, a call into this one says its folder is missing, and
            # ``_RegistryRef`` re-admits it the moment the folder is back.
            warning_key = (name, str(root))
            if not quiet and warning_key not in _warned_missing_projects:
                _warned_missing_projects.add(warning_key)
                log.warning(
                    "[fs] project %r folder is missing: %s — its files are unavailable until it's back "
                    "(other projects unaffected)",
                    name,
                    root,
                )
            missing.setdefault(name, root)
            continue
        projects.append(
            Project(
                name=name,
                root=root,
                write=bool(entry.get("write", False)),
                no_delete=bool(entry.get("no_delete", False)),
                recreate_root=recreate_root,
            )
        )
    return ProjectRegistry(projects, missing)


def missing_projects_warning(config) -> str | None:
    """The operator banner line for registered work folders that are missing (#3643), or
    ``None``. Feeds ``GET /api/runtime/status`` ``warnings[]``: live and self-clearing,
    so it disappears on the next poll once the folder is back.

    Only CONFIGURED folders count (explicit ``filesystem.projects`` or the ADR 0095
    registry): the default workspace is created by the tools' own build, so a fresh
    install that hasn't built yet isn't "missing" anything. Read-only and quiet — it's
    polled, so it never mkdirs and never re-logs the build's skip warnings."""
    missing = missing_projects(config)
    if not missing:
        return None
    listed = ", ".join(f"{entry['name']} ({entry['path']})" for entry in missing)
    one = len(missing) == 1
    return (
        f"Work {'folder is' if one else 'folders are'} missing: {listed}. The agent's file tools can't "
        f"reach {'it' if one else 'them'} until restored; other projects are unaffected."
    )


def missing_projects(config) -> list[dict[str, str]]:
    """Live, quiet structured counterpart of ``missing_projects_warning``."""
    if config is None or not bool(getattr(config, "filesystem_enabled", False)):
        return []
    if not (getattr(config, "filesystem_projects", None) or getattr(config, "projects", None)):
        return []
    missing = _registry_from_config(config, create=False, quiet=True).missing()
    implicit = getattr(config, "filesystem_workspace_is_implicit", False)
    return [
        {"name": name, "path": str(root)}
        for name, root in missing.items()
        if not (implicit and name == "workspace")
    ]


def project_roots(config) -> dict[str, str]:
    """``{project name: absolute root}`` for the fence the fs tools resolve against.

    The same ``_registry_from_config`` projection the tools use (explicit
    ``filesystem.projects`` or ADR 0095 registry plus implicit workspace, minus any root
    that isn't a directory), so a console turning a tool's project-relative path
    back into an absolute one can't disagree with where the tool actually read it.
    Empty when the filesystem primitive is off — the tools aren't bound then.
    Read-only: never mkdirs the default workspace (the tools' own build does)."""
    if not bool(getattr(config, "filesystem_enabled", True)):
        return {}
    registry = _registry_from_config(config, create=False)
    return {name: str(registry.get(name).root) for name in registry.names()}


def _handoff_title(state: Any) -> str | None:
    """A short title for a hand-off offered from inside a turn: the chat's first user
    message, trimmed (the console's own tab title isn't known server-side)."""
    messages = state.get("messages") if isinstance(state, dict) else None
    for m in messages or []:
        if isinstance(m, HumanMessage):
            text = (
                m.content
                if isinstance(m.content, str)
                else " ".join(str(p.get("text") or "") for p in m.content if isinstance(p, dict))
            )
            text = " ".join(text.split())
            if text:
                return text[:80] + ("…" if len(text) > 80 else "")
    return None


def _offer_editor_handoff(
    state: Any, config: Any, registry: ProjectRegistry, project: str, target: Path, line, editor_name: str
) -> str:
    """``open_in_editor``'s chat hand-off: offer the CALLING chat session to the next agent
    thread started in the editor under ``project``'s root (runtime/editor_handoff.py), so
    the operator can pick the conversation up in Zed. Returns the sentence the tool result
    appends, or "" when nothing was offered (``filesystem.editor_handoff: false``, an
    incognito chat, or no session — a tool invoked outside a graph turn). ``config`` is the LIVE config, so
    turning the switch off takes effect without a graph rebuild.

    The session id comes from the INJECTED graph state: ``current_session_id()`` reads
    empty inside a tool body (see ``tools.session._session_id_from``)."""
    if not bool(getattr(config, "filesystem_editor_handoff", True)):
        return ""
    # Never offer an INCOGNITO chat (ADR 0069): the Zed shim continues it with ordinary
    # turns, so the chat would silently lose its no-memory contract. The console's
    # "Continue in Zed" item is hidden for incognito tabs for the same reason.
    if isinstance(state, dict) and state.get("incognito"):
        return ""
    # Injected state first, contextvar only as the off-graph fallback.
    session_id = _session_id_from(state)
    if not session_id:
        return ""
    proj = registry.get(project)
    if proj is None:
        return ""
    from runtime import editor_handoff

    try:
        rel = target.relative_to(proj.root).as_posix()
        h = editor_handoff.offer(
            session_id, root=str(proj.root), project=project, path=rel, line=line, title=_handoff_title(state)
        )
        log.info("[handoff] offered session=%s root=%s via open_in_editor", session_id, h.root)
    except Exception:  # noqa: BLE001 — the file DID open; a hand-off failure must not turn that into an error
        log.warning("[fs] open_in_editor hand-off failed", exc_info=True)
        return ""
    who = _agent_display_name(config)
    where = "Zed's agent panel" if "zed" in Path(editor_name).name.lower() else "your editor's agent panel"
    return f"If you start a {who} thread in {where} within 2 minutes, it continues this chat."


def _agent_display_name(config: Any) -> str:
    name = str(getattr(config, "identity_name", "") or "").strip()
    if name and name != "protoagent":
        return name
    return (os.environ.get("AGENT_NAME") or "").strip() or "protoAgent"


class _RegistryRef:
    """Live project-registry handle — every fs tool resolves through this (#2836).

    ``build_fs_tools`` runs once per graph build and the tools it returns are
    long-lived closures, so a ``ProjectRegistry`` captured there is a SNAPSHOT:
    when ``onboard_project`` registered a project mid-turn (``HOST.apply_settings``
    reloads the config), the in-flight turn kept executing the old closures and
    the new project stayed invisible until the next turn. ``get()`` re-resolves
    the registry from the live config (the same ``HOST.config`` seam plugin
    routes read) on every call, so a mid-turn registration is visible to the
    very next tool call.

    The build-time config is the fallback, not just a default: headless/test
    contexts never wire the seam, and a RAISING getter (a mid-reload race) must
    degrade to the snapshot behavior — a broken seam never breaks a tool call.
    """

    def __init__(self, build_config, *, create: bool = True):
        self._build_config = build_config
        self._create = create
        # The build-time snapshot: the bind/no-bind gate in ``build_fs_tools``
        # is a build-time question, and it doubles as the fallback registry.
        self.build_registry = _registry_from_config(build_config, create=create)
        # Identity cache — the server swaps in a whole NEW config object on
        # reload, so ``is`` distinguishes generations without re-statting every
        # project dir (and re-logging skip warnings) on each tool call. Holding
        # the config object keeps its id() from being recycled.
        self._cached_config = build_config
        self._cached_registry = self.build_registry

    def _live_config(self):
        try:
            from graph.plugins.host import HOST

            if HOST.config is not None:
                live = HOST.config()
                if live is not None:
                    return live
        except Exception:  # noqa: BLE001 — degrade to the snapshot, never raise into a tool
            log.warning("[fs] live config read failed — falling back to the build-time config", exc_info=True)
        return self._build_config

    def get(self) -> ProjectRegistry:
        cfg = self._live_config()
        # A root that was missing when the cached registry was built and is a directory
        # again (re-cloned, volume remounted) is re-admitted HERE, on the next tool call:
        # the config object didn't change, so the identity check alone would never see
        # it (#3643). One stat per missing root per call; nothing when none are missing.
        if cfg is not self._cached_config or self._cached_registry.any_missing_returned():
            self._cached_registry = _registry_from_config(cfg, create=self._create)
            self._cached_config = cfg
        return self._cached_registry


def _announce_change(project: str, root: Path, target: Path) -> None:
    """Tell the console's code pane a file in ``project`` just changed (``fs.changed``, ADR
    0112) so its Diff tab and open file refresh on their own. A no-op while the pane is off;
    never raises into the tool."""
    try:
        from graph.fs_changes import publish_fs_changed

        rel = target.relative_to(root).as_posix() if target != root else "."
        publish_fs_changed(project, [rel], source="agent")
    except Exception:  # noqa: BLE001 — a live view must never cost a write
        log.debug("[fs] change announce failed", exc_info=True)


def code_pane_enabled(config) -> bool:
    """The console code pane toolset is on (ADR 0112, ``filesystem.code_pane``, default off).

    The pane reads through the fs fence, so it also needs ``filesystem.enabled``. The ONE
    predicate every consumer shares — ``show_code``'s binding, the ``/api/fs/file`` +
    ``/api/fs/diff`` gate and the ``code_pane`` block of ``/api/runtime/status`` that the
    console hides or shows the pane by — so they can't disagree about the state."""
    return bool(
        config is not None
        and getattr(config, "filesystem_enabled", False)
        and getattr(config, "filesystem_code_pane", False)
    )


def live_project_registry(fallback_config=None, *, create: bool = True) -> ProjectRegistry:
    """The fenced project registry exactly as the fs tools see it RIGHT NOW.

    For callers outside ``build_fs_tools`` that must honour the same fence — e.g.
    ``delegate_to(project=…)`` scoping a coding delegate to one registered project.
    Resolves through ``_RegistryRef`` (live ``HOST.config``, else ``fallback_config``),
    so a project registered mid-turn is visible here too. When the live config has
    ``filesystem.enabled: false`` the fs tools are not bound at all, so this returns an
    EMPTY registry rather than a fence nobody else is enforcing. Pass ``create=False`` for
    read-only lookups that must not create an implicit workspace."""
    ref = _RegistryRef(fallback_config, create=create)
    if not bool(getattr(ref._live_config(), "filesystem_enabled", False)):
        return ProjectRegistry([])
    return ref.get()


def _bypass_requested() -> bool:
    """True when the in-flight turn carries the per-turn ``bypass_permissions`` flag — the
    operator's explicit /bypass toggle, sent in the A2A request metadata (read live, so it's
    per-turn, not captured at tool-build time). Gated additionally by ``filesystem_bypass_allowed``
    at the call site, so a host can forbid bypass regardless of caller-supplied metadata."""
    from graph.middleware.request_context import caller_may_approve, current_request_metadata

    return caller_may_approve() and bool(current_request_metadata().get("bypass_permissions"))


# `read_file` memoization (opt-in, `tools.memoize_reads.enabled`) — found via a
# live-session transcript audit: the same file, read twice non-consecutively in one
# turn, returned byte-identical truncated content both times (stall_guard's stuck-
# loop detector only watches the trailing *contiguous* run, so a non-consecutive
# repeat like this passes it unnoticed). A file's content is static within a turn
# UNLESS the agent itself writes it, so a cached read is invalidated the moment a
# write to the SAME (project, path) lands later in the turn.
#
# Lives inside `read_file` itself (via InjectedState), not as middleware around it:
# an earlier middleware-based design that returned a cached result WITHOUT calling
# the real tool handler silently skipped the `on_tool_end` callback event the rest
# of the stack depends on (the console tool card, tool_durations, the turn's own
# stall-message logic) — verified empirically against a real graph run. Checking
# inside the tool body instead means the tool still "runs" (cheaply — no real read),
# so the normal callback path fires exactly as it does for every other call.
_WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})


def ask_before_write(config, project: str, path: str, title: str) -> str | None:
    """Ask the operator before a gated write (#6070). Returns a decline message for the
    tool to RETURN, or None to go ahead. Callers must not hold ``_edit_lock`` here, and
    nothing before this call may have side effects: interrupt() re-runs the tool body
    on resume."""
    # Opt-in (default off). A friction gate like run_command's: the per-turn /bypass
    # toggle skips it where the host permits bypass at all. Not the delete floor.
    if not bool(getattr(config, "filesystem_write_requires_approval", False)) or (
        bool(getattr(config, "filesystem_bypass_allowed", True)) and _bypass_requested()
    ):
        return None
    from graph.middleware.request_context import caller_may_approve
    from langgraph.types import interrupt

    if not caller_may_approve():
        log.warning("[fs] %s refused — caller can't approve: %s/%s", title, project, path)
        return (
            f"Not written: {path!r} needs the operator's approval, and this caller can't give it. "
            "Do not retry; say that the operator has to make or approve this change."
        )
    decision = interrupt({"kind": "approval", "title": title, "detail": path, "project": project})
    if not _approved(decision):
        # RETURN (not raise), same as run_command/delete_file: a decline is the
        # operator's choice, not a tool error.
        return (
            f"Write declined by the operator — not changed: {path!r}. "
            "Do not retry; wait for the operator's next instruction or ask how to proceed."
        )
    return None


def _this_turn_messages(state) -> list:
    messages = state.get("messages", []) if isinstance(state, dict) else getattr(state, "messages", None) or []
    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], HumanMessage):
            return list(messages[i + 1 :])
    return list(messages)


def _norm_pagination(value, default: int) -> int:
    """Coerce a possibly-absent/None/invalid `offset`/`limit` tool-call arg to the
    same clamped value `read_file` itself would actually use (``max(1, v)``) — NOT
    a naive ``v or default`` fallback, which wrongly jumps an explicit ``0`` (or
    any falsy value) all the way to the unrelated default instead of clamping it to
    1 like the real call does. Getting this wrong desyncs the memoization key from
    what actually ran: an explicit ``limit=0`` call effectively reads 1 line, but
    ``0 or _DEFAULT_READ_LINES`` would compare it as if it read 1000."""
    if value is None:
        return default
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _memoized_read(state, project: str, path: str, offset: int, limit: int, limit_was_explicit: bool) -> str | None:
    """The prior read's content to reuse, or None to read for real. Only a call
    whose EXACT (project, path, offset, limit) hasn't been written to since its read
    qualifies — a different offset OR limit is a different chunk of the file, not a
    repeat, so both are keyed in. The LAST event touching that key (read or write),
    scanned in turn order, decides.

    ``limit_was_explicit`` has to be part of the key too, separate from the numeric
    ``limit``: an UNSET limit and an explicit ``limit=1000`` both normalize to the
    same effective value (``_DEFAULT_READ_LINES``), but they can return DIFFERENT
    content — unset auto-extends past 1000 lines when the whole remainder still
    fits the char cap, an explicit 1000 never does. Comparing the numeric value
    alone would let an unset-limit call get served a truncated explicit-limit
    result (or vice versa) as "unchanged," silently hiding content one of the two
    calls actually would have returned."""
    if state is None:
        return None
    messages = _this_turn_messages(state)
    results_by_id = {
        m.tool_call_id: m for m in messages if isinstance(m, ToolMessage) and getattr(m, "tool_call_id", None)
    }
    last_content: str | None = None
    for msg in messages:
        if not isinstance(msg, AIMessage):
            continue
        for tc in msg.tool_calls or []:
            tc_name = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
            if tc_name == "keep_variation":
                # A keep can replace several files without naming any in its arguments.
                last_content = None
                continue
            tc_args = (tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", None)) or {}
            if tc_args.get("project") != project or tc_args.get("path") != path:
                continue
            if tc_name in _WRITE_TOOLS:
                last_content = None  # a later write invalidates any earlier cached read at ANY offset/limit
            elif (
                tc_name == "read_file"
                and _norm_pagination(tc_args.get("offset"), 1) == offset
                and _norm_pagination(tc_args.get("limit"), _DEFAULT_READ_LINES) == limit
                and (tc_args.get("limit") is not None) == limit_was_explicit
            ):
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                result = results_by_id.get(tc_id)
                if result is not None and getattr(result, "status", "success") != "error":
                    last_content = result.content if isinstance(result.content, str) else None
    return last_content


def _compact_run_output(body: str, threshold: int) -> str | None:
    """Spill ``body`` in full, then return its compacted form naming the spill path.

    Returns None when the spill write fails, so the caller falls back to the
    uncompacted output — compaction must never fail the tool call (#5784).
    """
    try:
        spill_path = _command_output.write_spill(body)
    except Exception as exc:  # noqa: BLE001 — any spill failure falls back to today's output
        log.debug("[fs] run_command output spill failed; returning uncompacted output: %s", exc)
        return None
    compacted = _command_output.compact_output(body, threshold=min(threshold, _MAX_READ_CHARS), spill_path=spill_path)
    if spill_path not in compacted:
        # Cleaning alone brought it under the threshold, so no omission marker was
        # added — still tell the agent where the original output lives.
        compacted += f"\n[output compacted; full output saved to {spill_path}]"
    return compacted


def build_fs_tools(config) -> list:
    """Build the fenced filesystem tools from config. Empty list when no valid
    projects are registered (so the primitive is inert by default)."""
    # The tools are long-lived closures; they resolve the registry through the
    # ref on EVERY call so a mid-turn registration (#2836) is visible same-turn.
    registry_ref = _RegistryRef(config)
    build_registry = registry_ref.build_registry
    if not build_registry.names() and not build_registry.missing():
        # Nothing usable AND nothing that could come back (no entry with both a name and
        # a path): the inert default, or junk config. Junk is an operator mistake, so
        # warn and name it instead of only INFO-logging that the tools are gone.
        configured = _configured_entries(config)
        if configured:
            log.warning(
                "[fs] no usable work folders — filesystem tools NOT bound. Fix or remove: %s",
                ", ".join(str(e.get("path") or e.get("name") or "?") for e in configured),
            )
        else:
            log.info("[fs] filesystem enabled but no valid projects registered — no tools")
        return []
    if not build_registry.names():
        # Every registered folder is missing. This used to unbind the whole toolset for
        # the session (#2251) and nothing re-bound it when the folder came back (#3643).
        # Bind anyway: a call into a missing project says so by name, and the live
        # registry re-admits a folder the moment it exists again.
        log.warning(
            "[fs] no registered work folder exists right now — filesystem tools stay bound and "
            "reach each project once its folder is back: %s",
            ", ".join(f"{n} ({p})" for n, p in build_registry.missing().items()),
        )
    allow_run = bool(getattr(config, "filesystem_allow_run", False))
    memoize_reads = bool(getattr(config, "tools_memoize_reads_enabled", False))
    # run_command is unsandboxed (arbitrary argv as the server user), so by
    # default each invocation is gated behind a HITL approval (the operator sees
    # the command + approves/denies). Forks can disable the gate (e.g. inside a
    # hardened container, or for a trusted autonomous deploy).
    run_requires_approval = bool(getattr(config, "filesystem_run_requires_approval", True))
    # Whether this HOST permits bypass-permissions mode at all (default True). When False, the
    # approval gate is enforced regardless of any caller-supplied bypass metadata.
    bypass_allowed = bool(getattr(config, "filesystem_bypass_allowed", True))
    # Opt-in write gate (#6070): edit_file matches first, then asks. See ask_before_write.
    write_requires_approval = bool(getattr(config, "filesystem_write_requires_approval", False))
    delete_requires_approval = bool(getattr(config, "filesystem_delete_requires_approval", True))
    # Safe-command allowlist (``filesystem.run_auto_approve``): argv-prefix entries whose
    # matching commands skip the approval prompt. Validated HERE — at every graph build,
    # so a settings save (hot reload) re-validates — with unusable entries dropped + warned.
    # Only consulted when the gate would otherwise fire; see tools/run_auto_approve.py.
    auto_approve_rules = compile_auto_approve(getattr(config, "filesystem_run_auto_approve", None)) if allow_run else []
    # Names an operator re-admits into run_command's otherwise-scrubbed env (see below).
    run_env_passthrough = tuple(getattr(config, "filesystem_run_command_env_passthrough", None) or ())
    # Long output of a SUCCESSFUL run is compacted (#5784); the full body goes to a spill file
    # the marker names. getattr defaults keep older config objects working.
    compact_output_enabled = bool(getattr(config, "filesystem_compact_command_output", True))
    compact_threshold = getattr(config, "filesystem_compact_command_output_threshold", 8000)
    if not isinstance(compact_threshold, int) or isinstance(compact_threshold, bool) or compact_threshold <= 0:
        compact_threshold = 8000

    def _mode(p: Project) -> str:
        if not p.write:
            return "ro"
        return "rw/no-delete" if p.no_delete else "rw"

    @tool
    def list_projects() -> str:
        """List the project workspaces you manage (name, path, and access mode:
        ``ro`` read-only, ``rw`` read-write, ``rw/no-delete`` read-write but deletes off)."""
        registry = registry_ref.get()
        lines = ["Managed projects:"]
        gone = registry.missing()
        for name in registry.names():
            p = registry.get(name)
            if _is_dir(p.root):
                lines.append(f"- {name}  [{_mode(p)}]  {p.root}")
            else:  # deleted since the registry was built
                gone[name] = p.root
        for name, root in gone.items():
            lines.append(f"- {name}  [missing]  {root} — folder not found; unavailable until it's back")
        if gone:
            lines.append("Tell the operator about a missing project folder instead of working around it.")
        return "\n".join(lines)

    @tool
    def list_dir(project: str, path: str = ".") -> str:
        """List a directory inside a managed project (path is relative to the project root)."""
        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_dir():
            return f"Error: not a directory: {path}"
        entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name))
        out = [f"{e.name}/" if e.is_dir() else e.name for e in entries[:_MAX_LIST]]
        more = f"\n… (+{len(entries) - _MAX_LIST} more)" if len(entries) > _MAX_LIST else ""
        return "\n".join(out) + more if out else "(empty)"

    @tool
    def read_file(
        project: str,
        path: str,
        offset: int = 1,
        limit: int | None = None,
        state: Annotated[Any, InjectedState] = None,
    ) -> str:
        # Unset ``limit`` returns offset→EOF whenever it fits the ~50K-char safety cap (a small
        # file still reads in one call regardless of line count); an explicit ``limit`` pages
        # exactly that many lines. A single line over ~50K chars is cut either way.
        """Read a text file inside a managed project (relative path).

        ``offset`` is a 1-based LINE number (the addressing ``search_files`` prints) and ``limit``
        a line COUNT (a hit at ``file.py:342`` → ``offset=320, limit=60``). Leave ``limit`` unset to read to EOF
        when it fits (~50K chars); a truncated result names the next offset to pass. For huge
        single lines (minified files) prefer ``search_files``.
        """
        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: no such file: {path}"
        if target.suffix.lower() in _IMAGE_MIMES:
            # A text read of an image is garbage or a decode error — point at the
            # tool that can actually show it to a vision model.
            return f"Error: {path} is an image — use view_image to look at it (read_file is text-only)."
        offset = max(1, offset)
        explicit_limit = None if limit is None else max(1, limit)
        effective_limit = explicit_limit if explicit_limit is not None else _DEFAULT_READ_LINES
        if (
            memoize_reads
            and _memoized_read(state, project, path, offset, effective_limit, explicit_limit is not None) is not None
        ):
            # A short pointer, not the content again — the saving is real context
            # tokens (the earlier full result is still visible earlier in this
            # turn's history), not just a skipped disk read.
            return f"(unchanged since the identical read earlier this turn — see that read_file result above for {project}/{path}.)"
        try:
            text = _read_text_verbatim(target)
        except OSError as exc:
            return f"Error: cannot read {path}: {exc}"
        # `\n`-only numbering (ADR 0112): the same lines search_files reports, the code pane
        # shows and the operator's editor counts — str.splitlines also breaks on \f, lone
        # \r, \x85, \u2028 … and put `search_files`'s hits on the wrong row.
        lines = split_lines(text, keepends=True)
        total = len(lines)
        # offset=1 must stay valid for an empty file (total=0) — `max(total, 1)`
        # keeps that floor without letting a LARGER offset silently skip the
        # check just because the file happens to be empty.
        if offset > max(total, 1):
            return f"Error: offset {offset} is past the end of {path} ({total} lines)."
        start = offset - 1
        remainder = lines[start:]
        if explicit_limit is None and sum(len(ln) for ln in remainder) <= _MAX_READ_CHARS:
            # No line-count cap was requested, and everything from `offset` to EOF
            # fits the char budget anyway — return it whole. Without this, a file
            # with more than _DEFAULT_READ_LINES short lines but well under the
            # char cap would truncate at the line count alone, a real regression
            # from the old char-only contract (confirmed live: a 2000-line, ~4KB
            # file used to read in one call and would otherwise now cut off at 1000).
            wanted = remainder
        else:
            wanted = lines[start : start + effective_limit]

        # Char safety net independent of `limit` — a run of pathologically long
        # lines (or one minified line) must not blow the budget just because it's
        # "only a few lines." Always include at least one line so a huge single
        # line still makes progress instead of returning nothing.
        selected: list[str] = []
        chars = 0
        line_truncated = False
        for ln in wanted:
            if selected and chars + len(ln) > _MAX_READ_CHARS:
                break
            if not selected and len(ln) > _MAX_READ_CHARS:
                selected.append(ln[:_MAX_READ_CHARS])
                chars += _MAX_READ_CHARS
                line_truncated = True
                break
            selected.append(ln)
            chars += len(ln)
        returned = len(selected)
        chunk = "".join(selected)
        reached_eof = (start + returned) >= total
        if offset == 1 and reached_eof and not line_truncated:
            return chunk  # the common case, unchanged: the whole (small) file in one call
        end_line = offset + returned - 1
        note = f"\n… (showing lines {offset}-{end_line} of {total}"
        if line_truncated:
            note += f"; line {offset} is longer than {_MAX_READ_CHARS} chars and was cut short — try search_files instead of paging through a line like that"
            if not reached_eof:
                # The line itself is unreadable in full, but the FILE isn't done —
                # without this the caller has no way to discover the rest exists.
                note += f"; call again with offset={end_line + 1} for the rest of the file"
        elif not reached_eof:
            note += f"; call again with offset={end_line + 1} for more"
        note += ")"
        return chunk + note

    @tool
    def view_image(project: str, path: str) -> str:
        """Look at an image file inside a managed project (PNG/JPEG/GIF/WebP); read_file is text-only."""
        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: no such file: {path}"
        mime = _IMAGE_MIMES.get(target.suffix.lower())
        if mime is None:
            return f"Error: {path} is not a viewable image — view_image supports .png, .jpg/.jpeg, .gif and .webp."
        try:
            size = target.stat().st_size
        except OSError as exc:
            return f"Error: cannot read {path}: {exc}"
        if size > _MAX_IMAGE_SOURCE_BYTES:
            # Refuse before the helper reads the whole file into memory to base64 it.
            return (
                f"Error: {path} is {size} bytes, over the {_MAX_IMAGE_SOURCE_BYTES}-byte "
                "view_image limit — that is too large to be a normal image (or it isn't one)."
            )
        text = f"{project}/{path} ({size} bytes, {mime})"
        # multimodal_tool_result reads the file, fits/downscales it and builds the
        # sentinel envelope the middleware turns into image blocks (vision) or a
        # described/text-only fallback. A ValueError (e.g. an unreadable file) comes
        # back as an Error string — this tool never raises into the runner.
        try:
            return multimodal_tool_result(text, images=[{"path": str(target), "mime": mime}])
        except ValueError as exc:
            return f"Error: {exc}"
        except OSError as exc:
            # The file vanished / became unreadable between the stat above and the
            # read inside the helper — still an Error string, never a raise.
            return f"Error: cannot read {path}: {exc}"

    @tool
    def find_files(project: str, pattern: str = "**/*") -> str:
        """Glob for files in a managed project (e.g. '**/*.py', '.tasks/*.jsonl')."""
        registry = registry_ref.get()
        try:
            root = registry.resolve(project, ".")
        except ValueError as exc:
            return f"Error: {exc}"
        try:
            matches = [p for p in root.glob(pattern) if p.is_file()]
        except (ValueError, OSError) as exc:
            return f"Error: bad pattern: {exc}"
        # .as_posix() (not str()) so the model gets a stable forward-slash contract on
        # Windows too — read_file/edit_file accept forward slashes there. On POSIX it's
        # identical to str(). (#2412)
        rels = [p.relative_to(root).as_posix() for p in matches[:_MAX_MATCHES]]
        more = f"\n… (+{len(matches) - _MAX_MATCHES} more)" if len(matches) > _MAX_MATCHES else ""
        return "\n".join(rels) + more if rels else "(no matches)"

    def _search_one(
        query: str,
        root: Path,
        base: Path,
        regex: bool,
        context_lines: int,
        include_generated: bool,
    ) -> str:
        """One query's whole search — the ripgrep fast path, else the Python walk — rendered
        with its own caps and notes. `search_files` calls this once per query (#5098), so the
        single-`query` and `queries` forms can't drift apart."""
        # Fast path: a literal directory search goes through ripgrep when it's on PATH
        # (#5097). rg honours .gitignore/.ignore — so a gitignored build cache (the
        # report's 8.3 GB `.turbo/cache`) is pruned at the walk instead of read file by
        # file — and renders back into the exact same `file:line` blocks. See
        # `_ripgrep_search` for what falls back here (regex, include_generated, rg
        # missing/erroring, an unreadable path).
        if not include_generated and not regex and base.is_dir():
            rg_result = _ripgrep_search(query, root, base, context_lines)
            if rg_result is not None:
                return rg_result

        if regex:
            try:
                pattern = _regex.compile(query)
            except _regex.error as exc:
                return f"Error: bad regex: {exc}"

            def matches(line: str) -> bool:
                # `timeout=` is the actual guarantee against a catastrophic-
                # backtracking pattern (e.g. `(a|a)+b`) — raises the builtin
                # TimeoutError, left uncaught here so it propagates straight out
                # of the search loop below and aborts the whole call immediately,
                # rather than re-triggering the same timeout on every remaining
                # line. Literal search (the default) has no backtracking risk.
                return pattern.search(line, timeout=_REGEX_MATCH_TIMEOUT_S) is not None
        else:

            def matches(line: str) -> bool:
                return query in line

        skipped_dirs = False
        unreadable = 0
        if base.is_file():
            files = [base]
        elif include_generated:
            files, _, unreadable = _walk_searchable(base, prune=False)
            # Same global order (and regular-files-only filter) the old rglob walk had.
            files = sorted(p for p in files if p.is_file())
        else:
            files, skipped_dirs, unreadable = _walk_searchable(base)

        blocks: list[str] = []
        n_matches = 0
        rendered_lines = 0
        skipped_binary = False
        hit_cap = False
        try:
            for f in files:
                if hit_cap:
                    break
                try:
                    if not include_generated and _is_probably_binary(f):
                        skipped_binary = True
                        continue
                    # Verbatim + `\n`-only lines: `read_text` translates a lone `\r` into a
                    # line break and `splitlines` adds \f, \x85, \u2028 …, so the `file:N` this
                    # prints disagreed with read_file(offset=N), the code pane and editors.
                    lines = split_lines(_read_text_verbatim(f))
                except OSError:
                    # A dangling symlink / file deleted mid-walk isn't "unreadable" — it's gone.
                    if f.exists():
                        unreadable += 1
                    continue
                # Stop SCANNING once the match cap is reached — a huge file with more
                # than _MAX_MATCHES hits shouldn't pay to enumerate all of them just to
                # throw the rest away below.
                hit_idx: list[int] = []
                for i, line in enumerate(lines):
                    if matches(line):
                        hit_idx.append(i)
                        if len(hit_idx) >= _MAX_MATCHES:
                            break
                if not hit_idx:
                    continue
                rel = f.relative_to(root).as_posix()
                if context_lines == 0:
                    for i in hit_idx:
                        blocks.append(f"{rel}:{i + 1}: {lines[i].strip()[:200]}")
                        n_matches += 1
                        rendered_lines += 1
                        if n_matches >= _MAX_MATCHES or rendered_lines >= _MAX_SEARCH_OUTPUT_LINES:
                            hit_cap = True
                            break
                    continue
                # Merge each match's [-context, +context] window into contiguous ranges
                # so overlapping/adjacent hits render as one block, not duplicated lines.
                ranges: list[list[int]] = []
                for i in hit_idx:
                    lo, hi = max(0, i - context_lines), min(len(lines) - 1, i + context_lines)
                    if ranges and lo <= ranges[-1][1] + 1:
                        ranges[-1][1] = max(ranges[-1][1], hi)
                    else:
                        ranges.append([lo, hi])
                hit_set = set(hit_idx)
                for lo, hi in ranges:
                    if blocks:
                        blocks.append("--")
                        rendered_lines += 1
                    for i in range(lo, hi + 1):
                        is_hit = i in hit_set
                        marker = ":" if is_hit else "-"
                        # The match line strips like the zero-context path does (a hit
                        # renders the same regardless of context_lines); context-only
                        # lines keep their indentation — that's the point of showing them.
                        text = lines[i].strip() if is_hit else lines[i]
                        blocks.append(f"{rel}{marker}{i + 1}{marker} {text[:200]}")
                        rendered_lines += 1
                        if is_hit:
                            n_matches += 1
                        # Checked on EVERY line, not just at range boundaries — a single
                        # merged range (e.g. from context_lines overlapping many nearby
                        # hits) must not blow past the budget before the next check.
                        if n_matches >= _MAX_MATCHES or rendered_lines >= _MAX_SEARCH_OUTPUT_LINES:
                            hit_cap = True
                            break
                    if hit_cap:
                        break
        except TimeoutError:
            return f"Error: regex took too long to match (possible catastrophic backtracking) — simplify the pattern: {query!r}"
        # One trailing note (never a `file:line`-shaped line) so a permission-denied
        # subtree can't pass for "searched, nothing there".
        note = f"\n(skipped {unreadable} unreadable path{'s' if unreadable != 1 else ''})" if unreadable else ""
        if hit_cap:
            # Two independent caps can trigger this: too many MATCHES, or too much
            # OUTPUT (e.g. wide context_lines around matches that were all already
            # found) — don't claim specifically "more matches" when it might just be
            # more context around matches already shown in full.
            return "\n".join(blocks) + "\n… (more matches or output; narrow the search or lower context_lines)" + note
        if blocks:
            return "\n".join(blocks) + note
        # Say what was NOT searched, so "(no matches)" can't be read as "not in this
        # repo" when the answer is sitting in a pruned tree.
        if skipped_dirs or skipped_binary:
            return (
                "(no matches; binary files and generated dirs were skipped — retry with include_generated=true to search those too)"
                + note
            )
        return "(no matches)" + note

    @tool
    def search_files(
        project: str,
        query: str = "",
        path: str = ".",
        regex: bool = False,
        context_lines: int = 0,
        include_generated: bool = False,
        queries: list[str] | None = None,
    ) -> str:
        # Context blocks: ``-`` marks context, ``:`` the match; adjacent matches merge, ``--``
        # separates blocks. The skipped-dir list stays in the docstring on purpose: the model
        # must be told what it is not being shown (test_fs_tools acceptance criterion).
        """Search text files under a project path; returns grep-style ``file:line`` matches (same addressing as ``read_file`` offsets).

        ``query`` is a literal substring unless ``regex=true`` (Python regex; a timed-out pattern
        errors — simplify and retry). ``context_lines`` works like grep -C. A literal search also
        skips anything .gitignore/.ignore excludes. Skipped unless ``include_generated=true``:
        binaries and __pycache__, .pytest_cache, .mypy_cache, .ruff_cache, .tox, .git, .venv,
        venv, node_modules, dist, .next, coverage, .turbo, storybook-static.
        Several patterns at once: pass ``queries`` (up to 8) instead of ``query`` — one ``## <query>`` section each.
        """
        if query and queries:
            return "Error: pass either query or queries, not both."
        if not query and not queries:
            return "Error: pass query or a non-empty queries list."
        if queries:
            if len(queries) > _MAX_SEARCH_QUERIES:
                return f"Error: at most {_MAX_SEARCH_QUERIES} queries per call."
            for n, q in enumerate(queries, 1):
                if not q.strip():
                    return f"Error: query {n} of {len(queries)} is empty."
        registry = registry_ref.get()
        try:
            base = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        root = registry.resolve(project, ".")
        context_lines = max(0, min(context_lines, _MAX_CONTEXT_LINES))
        if not queries:
            return _search_one(query, root, base, regex, context_lines, include_generated)

        # One section per query, in input order, each rendered by the same per-query path
        # with its own caps and notes. `out` pairs every line with its query's 1-based
        # position so the cut below can say which query it landed in.
        out: list[tuple[int, str]] = []
        for n, q in enumerate(queries, 1):
            if len(out) > _MAX_SEARCH_OUTPUT_LINES:
                break  # already over the total cap — don't pay for searches nobody will see
            if out:
                out.append((n, ""))
            out.append((n, f"## {q}"))
            result = _search_one(q, root, base, regex, context_lines, include_generated)
            out.extend((n, line) for line in result.split("\n"))
        if len(out) <= _MAX_SEARCH_OUTPUT_LINES:
            return "\n".join(line for _, line in out)
        kept = out[:_MAX_SEARCH_OUTPUT_LINES]
        # Never end on a bare `## <query>` heading (or the blank line before it): that would
        # read as a query that ran and found nothing.
        while len(kept) > 1 and (kept[-1][1] == "" or kept[-1][1] == f"## {queries[kept[-1][0] - 1]}"):
            kept.pop()
        shown = kept[-1][0]
        return (
            "\n".join(line for _, line in kept)
            + f"\n… (output cap reached after query {shown} of {len(queries)}; narrow the queries or split the call)"
        )

    def _write_gate(project: str, path: str, title: str) -> str | None:
        """See :func:`ask_before_write`. Callers must not hold ``_edit_lock`` here."""
        return ask_before_write(config, project, path, title)

    @tool
    def write_file(
        project: str, path: str, content: str, state: Annotated[Any, InjectedState] = None,
    ) -> str:
        """Write (create/overwrite) a text file in a read-write managed project."""
        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        proj = registry.get(project)
        if not proj.write:
            return f"Error: project {project!r} is read-only (write:false)."
        # Only replacing an existing file asks (#6070); creating a new one never does. Asked
        # before the mkdir/lock below, so a decline (or the interrupt's re-run) touches nothing.
        if target.is_file():
            declined = _write_gate(project, path, "Approve overwriting an existing file?")
            if declined is not None:
                return declined
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Same per-path lock as edit_file: unlocked, an edit_file that read the old
            # text before this write and wrote after it would silently undo this write
            # while both calls reported success.
            with _edit_lock(target):
                existed = target.exists()
                with turn_undo.record_write(state, registry, project, path, target, content):
                    _write_text_verbatim(target, content)
        except OSError as exc:
            return f"Error: cannot write {path}: {exc}"
        _announce_change(project, proj.root, target)
        return f"{'Overwrote' if existed else 'Created'} {path} ({len(content)} chars)."

    @tool
    def edit_file(
        project: str,
        path: str,
        old: str = "",
        new: str = "",
        edits: list[dict[str, str]] | None = None,
        state: Annotated[Any, InjectedState] = None,
    ) -> str:
        """Edit a file in a read-write project: replace the one exact occurrence of `old` with `new`,
        or pass `edits=[{"old": ..., "new": ...}, ...]` to change several places in ONE call —
        applied in order, each `old` must match exactly once, and nothing is written if any fails."""
        # Argument checks come first (#5098): a malformed call is refused before the file is
        # resolved, read or locked.
        if edits and (old or new):
            return "Error: pass either old/new or edits, not both."
        if not edits and not old:
            return "Error: pass old/new or a non-empty edits list."
        pairs: list[tuple[str, str]] | None = None
        if edits:
            total = len(edits)
            pairs = []
            for n, item in enumerate(edits, 1):
                item_old = item.get("old") if isinstance(item, dict) else None
                item_new = item.get("new") if isinstance(item, dict) else None
                if not isinstance(item_old, str) or not isinstance(item_new, str):
                    return f"Error: edit {n} of {total}: needs string `old` and `new` keys."
                if not item_old:
                    return f"Error: edit {n} of {total}: `old` is empty."
                if item_old == item_new:
                    return f"Error: edit {n} of {total}: `old` and `new` are identical — nothing to change."
                pairs.append((item_old, item_new))
        elif old == new:
            return "Error: `old` and `new` are identical — nothing to change."
        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        proj = registry.get(project)
        if not proj.write:
            return f"Error: project {project!r} is read-only (write:false)."
        if not target.is_file():
            return f"Error: no such file: {path}"

        def _apply(text: str) -> tuple[str | None, str | None]:
            """Apply the edit(s) to ``text`` in memory → (new_text, None) or (None, error)."""
            if pairs is not None:
                # List form (#5098): every pair is matched against the text as the earlier
                # pairs left it, all in memory — the file is written once, only if all apply.
                total = len(pairs)
                for n, (pair_old, pair_new) in enumerate(pairs, 1):
                    needle, replacement = pair_old, pair_new
                    if needle not in text and "\r\n" in text:
                        needle, replacement = _to_crlf(pair_old), _to_crlf(pair_new)
                    matches = text.count(needle)
                    if matches != 1:
                        shown = pair_old[:60].replace("\r\n", "⏎").replace("\n", "⏎").replace("\r", "⏎")
                        problem = "not found" if matches == 0 else f"not unique ({matches} matches) — add context"
                        return None, f"Error: edit {n} of {total}: old={shown}… {problem}"
                    text = text.replace(needle, replacement, 1)
                return text, None
            needle, replacement = old, new
            if needle not in text and "\r\n" in text:
                # A CRLF file and an LF needle (what a model almost always sends). Match in the
                # file's own convention rather than normalizing the file, so a one-line edit
                # doesn't rewrite every line ending in it.
                needle, replacement = _to_crlf(old), _to_crlf(new)
            if needle not in text:
                return None, f"Error: `old` not found in {path}."
            if text.count(needle) > 1:
                return None, f"Error: `old` is not unique in {path} ({text.count(needle)} matches) — add context."
            return text.replace(needle, replacement, 1), None

        if write_requires_approval:
            # #6070: a malformed or non-matching call returns its error with no question, so
            # match first (read-only, under the lock just for the read), then ask with NO lock
            # held. The write below re-reads and re-applies inside the lock, so a change made
            # during the pause is not clobbered.
            with _edit_lock(target):
                _, error = _apply(_read_text_verbatim(target))
            if error is not None:
                return error
            declined = _write_gate(project, path, "Approve file edit?")
            if declined is not None:
                return declined
            if not target.is_file():
                return f"Error: no such file: {path}"
        # Read→check→write is ONE critical section (#3400): a concurrent edit that lands
        # between the read and the write would be silently overwritten, and both calls
        # would report success.
        with _edit_lock(target):
            text, error = _apply(_read_text_verbatim(target))
            if error is not None:
                return error
            try:
                with turn_undo.record_write(state, registry, project, path, target, text):
                    _write_text_verbatim(target, text)
            except OSError as exc:
                return f"Error: cannot write {path}: {exc}"
        _announce_change(project, proj.root, target)
        if pairs is not None:
            return f"Edited {path} ({len(pairs)} edits)."
        return f"Edited {path}."

    @tool
    def delete_file(project: str, path: str, state: Annotated[Any, InjectedState] = None) -> str:
        # The approval is a permanent-delete floor that even bypass-permissions mode can't skip.
        """Permanently delete ONE file (not a directory) in a managed project (relative path).

        Refused in read-only and no-delete projects. Pauses for operator approval, even in
        bypass mode, unless the operator turned that off in Settings. Use ``run_command`` for directory trees.
        """
        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        proj = registry.get(project)
        if not proj.write:
            return f"Error: project {project!r} is read-only (write:false)."
        if proj.no_delete:
            return f"Error: project {project!r} forbids deletes (no_delete:true)."
        if target.is_dir():
            return f"Error: {path} is a directory — delete_file removes a single file (use run_command for trees)."
        if not target.is_file():
            return f"Error: no such file: {path}"
        # Permanent-delete floor (ADR 0083 D5, #2012): ask regardless of the per-turn /bypass
        # toggle that skips run_command's gate. Only the operator's saved setting turns it off.
        if delete_requires_approval:
            from langgraph.types import interrupt

            decision = interrupt(
                {
                    "kind": "approval",
                    "title": "Approve permanent file delete?",
                    "detail": path,
                    "project": project,
                    # A floor bypass can't skip — tell clients not to offer a standing "yes".
                    "session_allow": False,
                }
            )
            if not _approved(decision):
                # RETURN (not raise) a decline, same as run_command: a decline is the operator's
                # choice, not a tool error, and raising rendered an undismissable red block.
                return (
                    f"Delete declined by the operator — not deleted: {path!r}. "
                    "Do not retry; wait for the operator's next instruction or ask how to proceed."
                )
        try:
            with _edit_lock(target), turn_undo.record_write(state, registry, project, path, target, None):
                target.unlink()
        except OSError as exc:
            return f"Error: cannot delete {path}: {exc}"
        _announce_change(project, proj.root, target)
        return f"Deleted {path}."

    @tool
    def show_code(project: str, path: str, line: int, end_line: int | None = None, note: str = "") -> str:
        """Show a code range to the operator in the console's code pane, with a one-sentence ``note`` (≤280 chars) on why it matters.

        Use it to point at evidence instead of pasting large blocks. It doesn't read the file for you
        (use ``read_file``) and can't show secret-like or binary files. Get EXACT line numbers from
        ``search_files`` or a ``read_file`` offset — never count by eye. ``line`` is 1-based,
        ``end_line`` inclusive (default ``line``). The result echoes the range's first/last line —
        if wrong, call again. Works in read-only projects.
        """
        from graph.components import CODE_REF_NOTE_MAX, encode_component
        from tools.fs_secrets import is_secret_path
        from tools.fs_view import count_lines, open_regular, read_window, sniff_binary

        registry = registry_ref.get()
        try:
            target = registry.resolve(project, path)
        except ValueError as exc:
            return f"Error: {exc}"
        root = registry.get(project).root
        reason = is_secret_path(path) or is_secret_path(target.relative_to(root))
        if reason:
            return f"Error: {path} looks like a secret ({reason}) — the code pane won't show it."
        if not target.is_file():
            return f"Error: no such file: {path}"
        note = (note or "").strip()
        if len(note) > CODE_REF_NOTE_MAX:
            return f"Error: `note` is {len(note)} chars; keep it to one sentence (≤ {CODE_REF_NOTE_MAX})."
        try:
            # One verified-regular descriptor for both the sniff and the count (a FIFO
            # swapped in after is_file() must not block the tool).
            with open_regular(target) as fh:
                if sniff_binary(fh):
                    return f"Error: {path} is a binary file — the code pane shows text only."
                total = count_lines(fh)
                if not isinstance(line, int) or line < 1 or line > total:
                    return f"Error: line {line!r} is out of range for {path} ({total} lines)."
                end = line if end_line is None else end_line
                if end < line:
                    return f"Error: end_line ({end}) is before line ({line})."
                end = min(end, total)
                # Echo the range's first and last lines so the model can check it pointed
                # where it meant to (it often counts lines by eye) and re-point if not.
                fh.seek(0)
                first = read_window(fh, line, line).text
                fh.seek(0)
                last = read_window(fh, end, end).text if end != line else first
        except OSError as exc:
            return f"Error: cannot read {path}: {exc}"
        rel = target.relative_to(root).as_posix()
        where = f"{line}" if end == line else f"{line}-{end}"
        echo = f"L{line}: {_echo_line(first)}"
        if end != line:
            echo += f"  L{end}: {_echo_line(last)}"
        props = {"project": project, "path": rel, "line": line, "end_line": end, "note": note}
        # The human/model-facing text comes FIRST: server/chat.py lifts everything from the
        # sentinel on into the component frame and keeps this prefix as the tool card.
        return f"Showing {project}/{rel}:{where} to the operator. {echo}\n" + encode_component("code-ref", props)

    tools = [list_projects, list_dir, read_file, view_image, find_files, search_files]
    # `show_code` — the code pane's pointer tool (ADR 0112), an opt-in toolset
    # (`filesystem.code_pane`, default off): without the console pane there is nothing for
    # its `code-ref` chip to open, so the model never sees it. A save rebuilds the graph.
    if code_pane_enabled(config):
        tools.append(show_code)
    tools += [write_file, edit_file, delete_file]

    if code_pane_enabled(config) and any(
        build_registry.get(name).write for name in build_registry.names()
    ):
        from tools import turn_variants

        @tool
        def save_variation(label: str, state: Annotated[Any, InjectedState] = None) -> str:
            """Save this turn's file changes as a named variation (up to four).

            Make version one with the file tools, call save_variation with a short label,
            edit the files to make version two, then call save_variation again. Wait for
            each save before editing further. Retain the returned turn and variation IDs.
            """
            key = turn_undo.turn_key(state)
            if not key:
                return "Error: saving a variation requires a session and current turn."
            try:
                row = turn_variants.save_variant(*key, label=label, registry=live_project_registry(config), agent=True)
            except (turn_variants.UnknownVariant, turn_variants.VariantError, turn_variants.VariantConflict, OSError) as exc:
                return f"Error: {exc}"
            return f"Saved {row['label']!r} for turn {key[1]} as variation {row['id']}."

        @tool
        def keep_variation(turn: str, variant: str | None = None, state: Annotated[Any, InjectedState] = None) -> str:
            """Keep the operator's chosen variation and discard the others on 'Use this'.

            Pass the earlier turn ID returned by save_variation. Omit variant to keep the
            currently displayed version, or pass the variation ID the operator chose.
            """
            key = turn_undo.turn_key(state)
            if not key:
                return "Error: keeping a variation requires a session and current turn."
            try:
                if variant is None:
                    variant = turn_variants.list_variants(key[0], turn, pictures=False)["active"]
                    if not variant:
                        return "Error: this turn has no active variation."
                result = turn_variants.keep_variant(key[0], turn, variant, registry=live_project_registry(config), agent=True)
            except (turn_variants.UnknownVariant, turn_variants.VariantError, OSError) as exc:
                return f"Error: {exc}"
            if result.conflicts:
                return "Error: " + " ".join(row["reason"] for row in result.conflicts)
            if result.error:
                return f"Error: {result.error}. Unverified files: {result.unknown}"
            return result.message

        tools += [save_variation, keep_variation]

    # `open_in_editor` — bound only when the operator named their desktop editor. It is a
    # side effect on the operator's screen, not on the project, so it works in read-only
    # projects too; the fence is the same `registry.resolve` every other fs tool uses.
    editor_command = str(getattr(config, "filesystem_editor_command", "") or "").strip()
    try:
        editor_name = (_split_editor_command(editor_command) or [""])[0]
    except ValueError:
        # An unbalanced quote is an operator typo — never break the graph build over it.
        log.warning(
            "[fs] filesystem.editor_command is not a valid command line: %r — open_in_editor NOT bound", editor_command
        )
        editor_name = ""
    if editor_name:

        @tool
        def open_in_editor(
            project: str,
            path: str,
            line: int | None = None,
            state: Annotated[Any, InjectedState] = None,
        ) -> str:
            """Open a project file (optionally at ``line``) in the operator's own code editor so THEY can look at it.

            Use when they ask to open/see a file or to hand off a location worth their attention. It
            returns no contents — use ``read_file`` to read. Works in read-only projects.
            """
            registry = registry_ref.get()
            try:
                target = open_in_host_editor(registry, editor_command, project, path, line)
            except EditorOpenError as exc:
                return f"Error: {exc}"
            where = f"{path}:{line}" if line is not None else path
            opened = f"Opened {project}/{where} in {editor_name}."
            handoff = _offer_editor_handoff(
                state, registry_ref._live_config(), registry, project, target, line, editor_name
            )
            return f"{opened} {handoff}" if handoff else opened

        tools.append(open_in_editor)

    if allow_run:

        @tool
        async def run_command(
            project: str, command: str, timeout: float = 60.0, shell: str = "default",
            state: Annotated[Any, InjectedState] = None,
        ) -> str:
            # Dual-use like execute_code: arbitrary argv with a fenced cwd, not a sandbox.
            """Run a shell command in a managed project's directory (fenced cwd).

            Prefer read-only inspection (``git status``, ``gh pr list``); only mutate in read-write
            projects. ``shell``: ``"default"`` (cmd.exe on Windows, /bin/sh elsewhere), ``"powershell"``
            (pwsh off-Windows), ``"cmd"`` or ``"sh"``. PowerShell syntax REQUIRES ``shell="powershell"``.

            A child you background with ``&`` is NOT waited for: the call returns as soon as the
            command itself finishes, and the background process keeps running (you won't see its
            later output here). Redirect it to a file if you need that output.
            """
            registry = registry_ref.get()
            try:
                root = registry.resolve(project, ".")
            except ValueError as exc:
                return f"Error: {exc}"
            if not command.strip():
                return "Error: empty command."
            try:
                argv, runner = _platform_shell_argv(command, shell)
            except ValueError as exc:
                return f"Error: {exc}"
            # HITL approval gate (Sprint A): pause for the operator to approve
            # the command before it runs. interrupt() re-runs this fn from the
            # top on resume (the validation above is idempotent) and returns the
            # operator's decision. Denied → don't run.
            # Safe-command allowlist: only where the gate would otherwise fire, and only for
            # the POSIX grammar (cmd.exe / PowerShell have their own metacharacters the
            # matcher doesn't model). A match runs its shlex tokens DIRECTLY — no shell —
            # so the command that was matched is exactly the one that runs.
            auto = None
            if (
                auto_approve_rules
                and run_requires_approval
                and argv[:2] == ["/bin/sh", "-c"]
                and not (bypass_allowed and _bypass_requested())
            ):
                auto = match_auto_approve(command, auto_approve_rules)
            marker = ""
            if auto is not None:
                rule, argv = auto
                marker = f'(auto-approved: matches "{rule.entry}")\n'
                log.info("[fs] run_command auto-approved by run_auto_approve[%s]: %s", rule.entry, command)
            elif run_requires_approval and not (bypass_allowed and _bypass_requested()):
                from graph.middleware.request_context import caller_may_approve
                from langgraph.types import interrupt

                if not caller_may_approve():
                    # No card: this caller could only ever answer it itself.
                    log.warning("[fs] run_command refused — caller can't approve: %s", command)
                    return (
                        f"Not run: {command!r} needs the operator's approval, and this caller can't give it. "
                        "Do not re-run it; say that the operator has to run or approve this."
                    )
                decision = interrupt(
                    {
                        "kind": "approval",
                        "title": "Approve shell command?",
                        # The runner line shows the real executable chain, not just the
                        # inner command — approving PowerShell text that secretly ran
                        # under cmd.exe is exactly the #2518 failure.
                        "detail": f"{command}\n\nruns via: {runner}",
                        "project": project,
                    }
                )
                if not _approved(decision):
                    # RETURN (not raise): a decline is the operator's deliberate choice,
                    # not a tool failure — raising stamped status="error", which the chat
                    # rendered as a full-bleed red block the operator couldn't dismiss
                    # (and read as "something broke"). A normal result renders as an
                    # ordinary collapsed tool card. The message tells the model to stop,
                    # not retry, so a decline ends the attempt cleanly.
                    return (
                        f"Command declined by the operator — not run: {command!r}. "
                        "Do not re-run it; wait for the operator's next instruction or ask how to proceed."
                    )
            elif run_requires_approval:
                # Bypass-permissions mode (the operator's explicit per-turn /bypass toggle): the
                # approval gate is skipped. AUDIT every command that runs without confirmation.
                log.warning(
                    "[fs] run_command ran under bypass-permissions (no approval): %s (via %s)",
                    command,
                    runner,
                )
            # The command runs PROJECT code (its tests, build, scripts) — it must not inherit the
            # live agent's identity (A2A_AUTH_TOKEN, AGENT_NAME), its instance (PROTOAGENT_HOME
            # and friends → it could write real data) or credential-shaped vars. Operator names
            # in filesystem.run_command_env_passthrough are kept.
            base = scrub_agent_env(child_env(), passthrough=run_env_passthrough)
            from tools import turn_capture

            res = await turn_capture.run(
                state, registry, project, lambda: _shell_run(argv, cwd=str(root), timeout=timeout, base_env=base),
            )
            if res.error:
                raise ToolException(res.error)
            body = res.stdout or "(no output)"
            if res.stderr:
                body += f"\n[stderr]\n{res.stderr}"
            # Never compact a failing command (#5784): the operator and the model need the
            # full error output. Only a clean exit with long output is compacted.
            if res.returncode == 0 and compact_output_enabled and len(body) > compact_threshold:
                compacted = _compact_run_output(body, compact_threshold)
                if compacted is not None:
                    return marker + compacted
            return marker + body[:_MAX_READ_CHARS] + (f"\n(exit {res.returncode})" if res.returncode else "")

        tools.append(run_command)

    log.info("[fs] %d project(s), %d tool(s), run=%s", len(registry_ref.build_registry.names()), len(tools), allow_run)
    return tools
