"""Bounded project exploration and optimistic saves for the Code surface (ADR 0112)."""

from __future__ import annotations

import errno
import hashlib
import os
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path

from tools.fs_secrets import is_secret_path
from tools.fs_tools import _SKIP_DIRS, _edit_lock, _write_text_verbatim
from tools.fs_view import MAX_LINE_CHARS, MAX_LINES, MAX_RESPONSE_BYTES, open_regular, split_lines


class WorkspaceError(Exception):
    def __init__(self, status: int, code: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.code = code


def hidden(path: str) -> bool:
    return bool(is_secret_path(path)) or ".git" in path.replace("\\", "/").lower().split("/")


def revision(target: Path, text: str) -> str | None:
    """Issue a base revision only for losslessly round-trippable editor documents."""
    # CodeMirror has one line separator per document. Never normalize a mixed file.
    if len(text) > MAX_RESPONSE_BYTES or "\0" in text or "\ufffd" in text:
        return None
    remainder = text.replace("\r\n", "")
    if "\r" in remainder or ("\r\n" in text and "\n" in remainder):
        return None
    data = text.encode("utf-8")
    if len(data) > MAX_RESPONSE_BYTES:
        return None
    if text.count("\n") + int(not text.endswith("\n")) > MAX_LINES:
        return None
    if any(len(line) > MAX_LINE_CHARS for line in split_lines(text)):
        return None
    # Bind to the resolved path too. Repointing a project or a symlink invalidates a tab.
    return hashlib.sha256(os.fsencode(target) + b"\0" + data).hexdigest()


@contextmanager
def pinned_directory(
    directory: Path, *, listing: bool = False, on_missing: Callable[[Path, int | None], None] | None = None,
):
    """Keep a concurrent directory-to-link swap from redirecting a fenced operation.

    A restore may supply on_missing(path, parent_fd) to create one missing component
    under the pinned parent. Always open the result with the same no-follow checks.
    """
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("Expected a resolved directory.")
    if os.name == "nt":
        # Windows has no dir_fd. Hold each directory without FILE_SHARE_DELETE
        # so it cannot be renamed out from under subsequent pathname operations.
        import _winapi
        import stat

        with ExitStack() as stack:
            current = Path(directory.anchor)
            for part in directory.parts[1:]:
                current /= part
                # Zero access, share read/write, OPEN_EXISTING. BACKUP_SEMANTICS
                # opens directories and OPEN_REPARSE_POINT opens a junction itself.
                args = (str(current), 0, 3, _winapi.NULL, _winapi.OPEN_EXISTING, 0x02200000, _winapi.NULL)
                try:
                    handle = _winapi.CreateFile(*args)
                except FileNotFoundError:
                    if on_missing is None:
                        raise
                    on_missing(current, None)
                    handle = _winapi.CreateFile(*args)
                stack.callback(_winapi.CloseHandle, handle)
                info = current.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise OSError("Directory changed during file operation.")
            yield None
        return

    # A readable file may sit below traverse-only parents. Only scandir needs
    # a readable descriptor, and only on the destination directory.
    traverse = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
    flags = traverse | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor, flags)
    try:
        for index, part in enumerate(directory.parts[1:], start=1):
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if on_missing is None:
                    raise
                on_missing(Path(*directory.parts[:index + 1]), fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if listing:
            readable = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = readable
        yield fd
    finally:
        os.close(fd)


# Only retain saves for the lifetime of overlapping commands. The target lock
# orders publication with the command's final read, even across request threads.
_save_lock = threading.Lock()
_observers: dict[object, dict[Path, int]] = {}


@contextmanager
def observe_saves():
    token = object()
    with _save_lock:
        saves = _observers[token] = {}
    try:
        yield saves
    finally:
        with _save_lock:
            del _observers[token]


def save_document(root: Path, target: Path, text: str, base: str | None) -> str:
    """Create an empty file exclusively, or update an unchanged document under the agent lock."""
    rel = target.relative_to(root).as_posix()
    if target == root or hidden(rel):
        raise WorkspaceError(403, "denied", "This path cannot be edited.")
    new = revision(target, text)
    if new is None:
        raise WorkspaceError(
            400, "unsupported", "Save requires UTF-8 text with consistent line endings, "
            "up to 2 MiB, 20,000 lines and 2,000 characters per line.",
        )
    conflict = WorkspaceError(409, "conflict", "The file changed on disk. Compare your draft before reloading.")
    with _edit_lock(target), ExitStack() as stack:
        try:
            parent = stack.enter_context(pinned_directory(target.parent))
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            if base is not None:
                raise conflict from exc
            raise WorkspaceError(400, "bad_path", "Choose an existing folder.") from exc
        leaf = target if parent is None else Path(target.name)
        if target.resolve() != target:
            raise conflict
        if base is None:
            if text:
                raise WorkspaceError(400, "bad_request", "Create an empty file before editing it.")
            try:
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
                os.close(os.open(leaf, flags, 0o666, dir_fd=parent))
            except FileExistsError as exc:
                raise WorkspaceError(409, "exists", "A file already exists at this path.") from exc
            except FileNotFoundError as exc:
                raise WorkspaceError(400, "bad_path", "Choose an existing folder.") from exc
        else:
            try:
                with open_regular(leaf, dir_fd=parent) as fh:
                    data = fh.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES or revision(target, data.decode("utf-8")) != base:
                    raise conflict
            except (FileNotFoundError, UnicodeDecodeError) as exc:
                raise conflict from exc
            _write_text_verbatim(leaf, text, dir_fd=parent)
        with _save_lock:
            for saves in _observers.values():
                saves[target] = time.monotonic_ns()
    return new


def explore(root: Path, folder: Path, query: str) -> dict:
    """One directory, or a bounded literal search of relative paths and UTF-8 lines."""
    rows: list[dict] = []
    needle = query.casefold()
    pending = [folder]
    deadline = time.monotonic() + 2
    remaining = 32 * 1024 * 1024
    visited = 0
    truncated = False
    limit = 100 if needle else 1000
    while pending:
        directory = pending.pop()
        if directory.resolve() != directory:
            continue
        with ExitStack() as stack:
            try:
                parent = stack.enter_context(pinned_directory(directory, listing=True))
                entries = stack.enter_context(os.scandir(directory if parent is None else parent))
            except (OSError, ValueError):
                if directory == folder:
                    raise
                continue
            for entry in entries:
                visited += 1
                if visited > 25_000 or remaining <= 0 or time.monotonic() > deadline or len(rows) >= limit:
                    truncated = True
                    pending.clear()
                    break
                path = directory / entry.name
                rel = path.relative_to(root).as_posix()
                if hidden(rel) or entry.is_symlink() or not _valid_utf8(rel):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if not is_dir and not entry.is_file(follow_symlinks=False):
                        continue
                    if not needle:
                        rows.append({"path": rel, "kind": "dir" if is_dir else "file"})
                    elif is_dir:
                        if entry.name not in _SKIP_DIRS:
                            pending.append(path)
                    elif needle in rel.casefold():
                        rows.append({"path": rel, "kind": "file"})
                    elif entry.stat(follow_symlinks=False).st_size <= MAX_RESPONSE_BYTES and path.resolve() == path:
                        leaf = path if parent is None else Path(entry.name)
                        with open_regular(leaf, dir_fd=parent) as fh:
                            data = fh.read(MAX_RESPONSE_BYTES + 1)
                        remaining -= len(data)
                        if b"\0" in data:
                            continue
                        for number, line in enumerate(data.decode("utf-8").split("\n"), 1):
                            if needle in line.casefold():
                                rows.append({"path": rel, "kind": "file", "line": number, "preview": line.strip()[:180]})
                                if len(rows) >= limit:
                                    truncated = True
                                    break
                except (OSError, UnicodeDecodeError):
                    continue
    rows.sort(key=lambda row: (row["kind"] != "dir", row["path"].casefold()))
    return {"entries": rows, "truncated": truncated}


def _valid_utf8(path: str) -> bool:
    try:
        path.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False
