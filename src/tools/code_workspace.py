"""Bounded project exploration and optimistic saves for the Code surface (ADR 0112)."""

from __future__ import annotations

import hashlib
import os
import time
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
    with _edit_lock(target):
        if target.resolve() != target:
            raise conflict
        if base is None:
            if text:
                raise WorkspaceError(400, "bad_request", "Create an empty file before editing it.")
            try:
                with target.open("xb"):
                    pass
            except FileExistsError as exc:
                raise WorkspaceError(409, "exists", "A file already exists at this path.") from exc
            except FileNotFoundError as exc:
                raise WorkspaceError(400, "bad_path", "Choose an existing folder.") from exc
        else:
            try:
                with open_regular(target) as fh:
                    data = fh.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES or revision(target, data.decode("utf-8")) != base:
                    raise conflict
            except (FileNotFoundError, UnicodeDecodeError) as exc:
                raise conflict from exc
            _write_text_verbatim(target, text)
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
        try:
            entries = os.scandir(directory)
        except OSError:
            if directory == folder:
                raise
            continue
        with entries:
            for entry in entries:
                visited += 1
                if visited > 25_000 or remaining <= 0 or time.monotonic() > deadline or len(rows) >= limit:
                    truncated = True
                    pending.clear()
                    break
                path = Path(entry.path)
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
                        with open_regular(path) as fh:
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
