"""Bounded before/after capture for the agent's run_command tool."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from tools import turn_undo
from tools.code_workspace import _valid_utf8, hidden, observe_saves, pinned_directory
from tools.fs_tools import _SKIP_DIRS, _edit_lock
from tools.fs_view import MAX_RESPONSE_BYTES

log = logging.getLogger(__name__)
_MAX_ENTRIES = 25_000
_SCAN_SECONDS = 1.0
_COPY_BYTES = 32 * 1024 * 1024
_PEEK_ENTRIES = 10_000
# Regenerable tool caches. Every test run rewrites them; reporting that would be noise.
_CACHES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_GIT_MOVED = "This command changed the Git branch or commit."
_GIT_COMMIT = "This turn made a Git commit, which undo does not reverse."
_COPY_LIMIT = "The command copy limit was reached before this file was copied."

# Only metadata lives here. A cache miss (including eviction or restart) costs a
# bounded baseline read. Never reuse an index across sessions or project moves.
class _Stamp(NamedTuple):
    size: int
    mtime: int
    ctime: int
    inode: int
    mode: int


class _Baseline(NamedTuple):
    stamp: _Stamp
    revision: str | None
    digest: str | None
    over_budget: bool = False


_Index = dict[str, _Baseline]
_indexes: OrderedDict[tuple[Path, Path], _Index] = OrderedDict()
_index_lock = threading.Lock()


@dataclass
class _Scan:
    files: dict[str, _Stamp] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    nonfiles: set[str] = field(default_factory=set)
    # Unscanned places: a skipped folder's or hidden entry's stamp and its direct children.
    skipped: dict[str, dict[str, _Stamp]] = field(default_factory=dict)
    hidden: dict[str, dict[str, _Stamp]] = field(default_factory=dict)
    peeked: int = 0


def _stamp(info: os.stat_result) -> _Stamp:
    return _Stamp(info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, stat.S_IMODE(info.st_mode))


def _peek(scan: _Scan, path: Path, info: os.stat_result) -> dict[str, _Stamp]:
    """Stat only, never read: catches a created, removed or replaced direct child."""
    stamps = {"": _stamp(info)}
    if stat.S_ISDIR(info.st_mode):
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if scan.peeked >= _PEEK_ENTRIES:
                        break
                    scan.peeked += 1
                    stamps[entry.name] = _stamp(entry.stat(follow_symlinks=False))
        except OSError:
            stamps["/unreadable"] = _Stamp(0, 0, 0, 0, 0)
    return stamps


def _scan(root: Path) -> _Scan:
    scan = _Scan()
    if hidden(root.as_posix()):
        raise OSError("Protected project root")
    pending = [""]
    deadline = time.monotonic() + _SCAN_SECONDS
    visited = 0
    while pending:
        prefix = pending.pop()
        directory = root / prefix
        try:
            with pinned_directory(directory, listing=True) as parent, os.scandir(
                directory if parent is None else parent
            ) as entries:
                for entry in entries:
                    visited += 1
                    rel = prefix + entry.name
                    # Ancestors were filtered before descent. Do not stat a hidden leaf.
                    excluded = hidden(entry.name) or not _valid_utf8(entry.name)
                    if visited > _MAX_ENTRIES or time.monotonic() > deadline:
                        where = (prefix or ".") if excluded else rel
                        scan.errors.append(f"Command scan limit reached at {where}.")
                        return scan
                    if excluded:
                        # Disclose a change without reading it. Git is covered by HEAD.
                        if hidden(entry.name) and _valid_utf8(entry.name) and entry.name.casefold() != ".git":
                            try:
                                path = directory / entry.name
                                scan.hidden[rel] = _peek(scan, path, path.lstat())
                            except OSError:
                                scan.hidden[rel] = {"": _Stamp(0, 0, 0, 0, 0)}
                        continue
                    try:
                        if entry.is_symlink():
                            scan.nonfiles.add(rel)
                            continue
                        # On Windows DirEntry.stat() can report a zero inode.
                        info = (os.lstat(directory / entry.name) if os.name == "nt"
                                else entry.stat(follow_symlinks=False))
                        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            scan.nonfiles.add(rel)
                        elif stat.S_ISREG(info.st_mode):
                            scan.files[rel] = _stamp(info)
                        else:
                            scan.nonfiles.add(rel)
                            if not stat.S_ISDIR(info.st_mode):
                                pass
                            elif entry.name not in _SKIP_DIRS:
                                pending.append(rel + "/")
                            elif entry.name not in _CACHES:
                                scan.skipped[rel] = _peek(scan, directory / entry.name, info)
                    except OSError:
                        scan.errors.append(f"Could not inspect {rel}.")
        except OSError:
            scan.errors.append(f"Could not scan {prefix or '.'}.")
    return scan


def _read_git(path: Path, limit: int = 4096) -> str:
    with open(path, "rb") as stream:  # read-only: never lock, refresh or write anything in .git
        return stream.read(limit).decode("utf-8", "replace")


def _resolve_ref(gitdir: Path, common: Path, ref: str) -> str | None:
    """A loose ref (per-worktree first), else packed-refs. Follows symbolic refs."""
    for _ in range(5):
        if not ref.startswith("refs/") or ".." in ref.split("/"):
            return None
        value = None
        for base in (gitdir, common):
            try:
                value = _read_git(base / ref).strip()
                break
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                continue
        if value is None:
            try:
                with open(common / "packed-refs", "rb") as stream:
                    for line in stream:
                        sha, _, name = line.decode("utf-8", "replace").strip().partition(" ")
                        if name == ref and not sha.startswith(("#", "^")):
                            return sha
            except FileNotFoundError:
                pass
            return None
        if not value.startswith("ref:"):
            return value
        ref = value[4:].strip()
    return None


def _git_head(root: Path) -> tuple | None:
    """Branch, commit and stash of the repository holding root, read straight from disk.

    No git process (it could take locks or refresh the index). A worktree's ``.git`` is a
    file naming its gitdir; shared refs live in the gitdir's ``commondir``.
    """
    try:
        for directory in (root, *root.parents):
            dot = directory / ".git"
            try:
                info = dot.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(info.st_mode):
                gitdir = dot
            else:
                text = _read_git(dot).strip()
                if not text.startswith("gitdir:"):
                    return ("unreadable",)
                gitdir = directory / text[7:].strip()
            try:
                common = gitdir / _read_git(gitdir / "commondir").strip()
            except FileNotFoundError:
                common = gitdir
            head = _read_git(gitdir / "HEAD").strip()
            if head.startswith("ref:"):
                branch = head[4:].strip()
                commit = _resolve_ref(gitdir, common, branch)
            else:
                branch, commit = None, head
            return branch, commit, _resolve_ref(gitdir, common, "refs/stash")
        return None
    except OSError:
        return ("unreadable",)


def _baseline(key, registry, root: Path):
    git = _git_head(root)
    session, available = turn_undo.baseline_ids(key, registry)
    with _index_lock:
        previous = _indexes.get((session, root), {})
    scan = _scan(root)
    index: _Index = {}
    copies = {}
    skipped = []
    remaining = _COPY_BYTES
    for rel, stamp in scan.files.items():
        cached = previous.get(rel)
        if cached and cached.stamp == stamp:
            # Retry a missing blob, but don't rotate a project larger than the
            # journal through the cache on every command. A new stamp retries it.
            if cached.digest is None or cached.digest in available or cached.over_budget:
                index[rel] = cached
                continue
        if stamp.size > MAX_RESPONSE_BYTES:
            continue
        if stamp.size > remaining:
            skipped.append(rel)
            continue
        remaining -= stamp.size
        target = root / rel
        try:
            rev, text, mode = turn_undo._before(target)
            if rev == turn_undo._ABSENT or mode != stamp.mode or _stamp(target.lstat()) != stamp:
                continue
        except OSError:
            continue
        digest = None
        if rev is not None and text is not None:
            data = text.encode("utf-8")
            if len(data) != stamp.size:
                continue
            digest = hashlib.sha256(data).hexdigest()
            if digest not in available:
                copies[digest] = text, len(data)
        index[rel] = _Baseline(stamp, rev, digest)
    if copies:
        available = turn_undo.store_baselines(key, registry, copies)
    # An uncopied file matters only if the command changes it, which gets its own reason.
    for rel, item in index.items():
        if item.digest and item.digest not in available:
            index[rel] = item._replace(over_budget=True)
        elif item.over_budget:
            index[rel] = item._replace(over_budget=False)
    with _index_lock:
        _indexes[session, root] = index
        _indexes.move_to_end((session, root))
        while len(_indexes) > 8:
            _indexes.popitem(last=False)
    return scan, index, set(skipped), git


def _finish(key, registry, project, root, baseline, saves, running, pending):
    before, index, skipped, git = baseline
    after = _scan(root)
    head = _git_head(root)
    moved = git != head
    warnings = before.errors + after.errors
    if not warnings:  # a cut-short walk can't compare unscanned places; it is incomplete anyway
        outside = sorted(rel for rel in before.skipped.keys() | after.skipped.keys()
                         if before.skipped.get(rel) != after.skipped.get(rel))
        if outside:
            warnings.append(f"Changes in {turn_undo.name_list(outside)} are not covered by undo.")
        secret = sorted(rel for rel in before.hidden.keys() | after.hidden.keys()
                        if before.hidden.get(rel) != after.hidden.get(rel))
        if secret:
            warnings.append("Changes in hidden or secret-like paths "
                            f"({turn_undo.name_list(secret)}) are not covered by undo.")
    if running:
        warnings.append(turn_undo.COMMAND_RUNNING)
    changes = {}
    # Saves can be invisible to a partial scan, or even restore the original stamp.
    saved_paths = {path.relative_to(root).as_posix() for path in saves.copy() if path.is_relative_to(root)}
    for rel in sorted(before.files.keys() | after.files.keys() | saved_paths):
        if before.files.get(rel) == after.files.get(rel) and rel not in saved_paths:
            continue
        target = root / rel
        # A partial walk must never turn an unseen existing file into a creation.
        prior, digest, prior_mode = None, None, None
        if rel in index:
            prior, digest = index[rel].revision, index[rel].digest
            prior_mode = index[rel].stamp.mode
        elif rel not in before.files and rel not in before.nonfiles and not before.errors:
            prior = turn_undo._ABSENT
        # Registry resolution trims whitespace and rejects leading tildes. A
        # non-round-tripping name must never restore to a different destination.
        if rel != rel.strip() or rel.startswith("~") or hidden(rel):
            changes[rel] = {"reason": "This path cannot be restored safely."}
            continue
        if moved:
            # Restoring would write the old branch's bytes over the new one as uncommitted edits.
            changes[rel] = {"reason": _GIT_MOVED}
            continue
        current = current_mode = None
        with _edit_lock(target):
            if rel in after.files:
                if after.files[rel].size <= MAX_RESPONSE_BYTES:
                    try:
                        current, _, current_mode = turn_undo._before(target)
                    except OSError:
                        pass
            elif rel in before.files and rel not in after.nonfiles and not after.errors:
                current = turn_undo._ABSENT
            saved = target in saves
        delta = changes[rel] = {"changed": saved}
        if prior is None and rel in skipped:
            delta["reason"] = _COPY_LIMIT
        elif prior is None or current is None:
            delta["reason"] = "Could not capture the prior or current file safely."
        else:
            delta.update(prior_revision=prior, last_revision=current, blob=digest,
                         prior_mode=prior_mode, last_mode=current_mode)
    if moved:
        # A plain commit moves HEAD on the same branch but leaves the working files alone.
        commit = (git and head and len(git) == len(head) == 3 and git[0] == head[0] and git[2] == head[2])
        warnings.append(_GIT_COMMIT if commit and not changes else _GIT_MOVED)
    turn_undo.record_command(key, registry, project, changes, warnings, pending=pending)


async def run(state, registry, project, command):
    """Run the approved shell call exactly once, even when the journal is unavailable."""
    try:
        key = turn_undo.turn_key(state)
    except Exception:
        log.warning("Could not identify command for undo", exc_info=True)
        key = None
    if not key:
        return await command()
    with observe_saves() as saves:
        baseline = pending = None
        try:
            workspace = registry.get(project)
            if workspace.write:
                baseline = await asyncio.to_thread(_baseline, key, registry, workspace.root)
                pending = await asyncio.to_thread(turn_undo.begin_command, key, registry, project)
        except Exception:
            log.warning("Could not prepare command undo", exc_info=True)
        if pending is None:
            turn_undo.note_unrecorded(state, "run_command", project, registry)
        result = None
        try:
            result = await command()
            return result
        finally:
            running = result is None or getattr(result, "still_running", False)
            if baseline is not None:
                try:
                    await asyncio.to_thread(_finish, key, registry, project, workspace.root, baseline, saves, running, pending)
                except Exception:
                    log.warning("Could not record command for undo", exc_info=True)
                    reason = turn_undo.COMMAND_RUNNING if running else ""
                    turn_undo.note_unrecorded(state, "run_command", project, registry, reason=reason)
            elif running:
                turn_undo.note_unrecorded(state, "run_command", project, registry, reason=turn_undo.COMMAND_RUNNING)
