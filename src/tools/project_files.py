"""Read and write a set of files in one managed project, for work made outside a turn's file tools.

A plugin that builds files elsewhere (a swarm, for example) uses this to take a snapshot of a
project and to put its result back. It adds no rules of its own: the project registry is the
fence, secret-like and Git paths stay closed, each write takes the same per-file lock as
``edit_file``, and each write lands in the per-turn undo journal (ADR 0112). A caller that is
not in a chat turn passes :func:`journal_state`, so the operator can undo that write too.
"""

from __future__ import annotations

import hashlib
import logging
import os
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from tools import turn_undo
from tools.code_workspace import hidden
from tools.fs_tools import (
    ProjectRegistry, _announce_change, _edit_lock, _is_probably_binary, _to_crlf, _walk_searchable,
    _write_text_verbatim, live_project_registry,
)
from tools.fs_view import MAX_RESPONSE_BYTES, open_regular

log = logging.getLogger(__name__)
MAX_LISTED = 3000


class ProjectFilesError(ValueError):
    """The request can't be met. ``paths`` names the files at fault, if any."""

    def __init__(self, message: str, paths: list[str] | None = None):
        super().__init__(message)
        self.paths = paths or []


class FilesChanged(ProjectFilesError):
    """Files on disk are not what the work was based on. Nothing was written."""


def digest(text: str) -> str:
    """Line endings don't count as a change: a CRLF project keeps its own."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8", "surrogatepass")).hexdigest()


def journal_state(session: str, turn: str) -> dict:
    """The state the undo journal needs, for a write the operator made outside a chat turn."""
    from langchain_core.messages import HumanMessage

    return {"session_id": session, "messages": [HumanMessage(content="", id=turn)]}


def projects(config=None) -> list[dict]:
    registry = live_project_registry(config, create=False)
    return [{"name": name, "path": str(p.root), "write": p.write} for name in registry.names() if (p := registry.get(name))]


def _target(registry: ProjectRegistry, project: str, path: str) -> tuple[Path, str]:
    """The fenced file and its real project-relative path. Links are followed before the checks."""
    try:
        target = registry.resolve(project, path)
    except ValueError as exc:
        raise ProjectFilesError(str(exc), [path]) from exc
    rel = target.relative_to(registry.get(project).root).as_posix()
    if rel == ".":
        raise ProjectFilesError("Name a file, not the project itself", [path])
    if hidden(path) or hidden(rel):
        raise ProjectFilesError(f"{path} looks like a secret or Git file", [path])
    return target, rel


def _read(target: Path) -> str | None:
    """The file's exact text, or None when there is no file."""
    try:
        with open_regular(target) as stream:
            data = stream.read(MAX_RESPONSE_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProjectFilesError(f"Cannot read {target.name}: {exc.strerror or exc}", [target.name]) from exc
    if len(data) > MAX_RESPONSE_BYTES or b"\0" in data:
        raise ProjectFilesError(f"{target.name} is too large or not a text file", [target.name])
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProjectFilesError(f"{target.name} is not a UTF-8 text file", [target.name]) from exc


def _listed(root: Path, base: Path, limit: int):
    """Readable text files below ``base`` with their size, skipping generated folders and secrets."""
    found = []
    for path in _walk_searchable(base)[0]:
        rel = path.relative_to(root).as_posix()
        try:
            if path.is_symlink() or hidden(rel) or not path.is_file() or path.stat().st_size > limit or _is_probably_binary(path):
                continue
            found.append((rel, path.stat().st_size))
        except OSError:
            continue
        if len(found) >= MAX_LISTED:
            break
    return found


def list_files(project: str, *, limit: int, config=None) -> list[dict]:
    """Text files of a project that fit in ``limit`` bytes, for a picker."""
    registry = live_project_registry(config, create=False)
    try:
        root = registry.resolve(project)
    except ValueError as exc:
        raise ProjectFilesError(str(exc)) from exc
    return [{"path": rel, "size": size} for rel, size in _listed(root, root, limit)]


def read_files(project: str, paths: list[str], *, limit: int, config=None) -> dict[str, str]:
    """A snapshot of the named files. A folder means the text files in it."""
    registry = live_project_registry(config, create=False)
    out: dict[str, str] = {}
    total = 0
    for path in paths:
        try:
            whole = registry.resolve(project, path)
        except ValueError as exc:
            raise ProjectFilesError(str(exc), [path]) from exc
        root = registry.get(project).root
        found = False
        folder = whole.is_dir()
        names = [rel for rel, _ in _listed(root, whole, limit)] if folder else [path]
        for name in names:
            target, rel = _target(registry, project, name)
            if rel in out:
                found = True
                continue
            try:
                text = _read(target)
            except ProjectFilesError:
                # A folder means the text it holds, so a file in another encoding is left out.
                if folder:
                    continue
                raise
            if text is None:
                raise ProjectFilesError(f"No such file: {name}", [name])
            found = True
            total += len(text)
            if total > limit:
                raise ProjectFilesError(f"The chosen files come to more than {limit:,} characters. Choose fewer or smaller files.")
            out[rel] = text
        if not found:
            raise ProjectFilesError(f"No text files in {path}", [path])
    return out


def write_files(
    state: Any, project: str, files: dict[str, str], *, known: dict[str, set[str | None]] | None = None,
    replace: bool = False, config=None, approve=None,
) -> dict:
    """Write every file or none. Returns ``{created, changed, unchanged}`` with real relative paths.

    ``known`` maps a path to digests of contents this work may replace: the snapshot it started
    from and its own earlier writes. ``None`` in the set means the file may also be absent. Any
    other state raises :class:`FilesChanged`, unless the operator chose ``replace``. ``approve(paths)`` may ask about the files it will
    replace, and returns a refusal or None. It runs before anything is locked or written.
    """
    registry = live_project_registry(config)
    proj = registry.get(project)
    if proj is None:
        raise ProjectFilesError(f"Unknown project: {project}")
    targets: dict[str, tuple[Path, str]] = {}
    for path, text in files.items():
        target, rel = _target(registry, project, path)
        if any(target == other for other, _ in targets.values()):
            raise ProjectFilesError(f"Two files lead to {rel}", [path])
        targets[rel] = target, text
    if not proj.write:
        raise ProjectFilesError(f"{project} is read-only")
    known = known or {}

    def compare():
        prior, moved = {}, []
        for rel, (target, text) in targets.items():
            prior[rel] = now = _read(target)
            fine = known.get(rel, {None}) | {digest(text)}
            if not replace and (None if now is None else digest(now)) not in fine:
                moved.append(rel)
        if moved:
            raise FilesChanged("These files are not what this work was based on: " + ", ".join(moved), moved)
        return prior

    prior = compare()
    replacing = [rel for rel, now in prior.items() if now is not None and digest(now) != digest(targets[rel][1])]
    if replacing and approve and (refusal := approve(replacing)):
        raise ProjectFilesError(refusal, replacing)

    result = {"created": [], "changed": [], "unchanged": []}
    done: list[str] = []
    made: list[Path] = []
    with ExitStack() as locks:
        for target in sorted(target for target, _ in targets.values()):
            locks.enter_context(_edit_lock(target))
        prior = compare()

        def put(rel, text):
            target = targets[rel][0]
            with turn_undo.record_write(state, registry, project, rel, target, text):
                if text is None:
                    target.unlink(missing_ok=True)
                else:
                    _write_text_verbatim(target, text)

        try:
            for rel, (target, text) in targets.items():
                now = prior[rel]
                if now is not None and digest(now) == digest(text):
                    result["unchanged"].append(rel)
                    continue
                for folder in [p for p in reversed(target.parents) if not p.exists()]:
                    folder.mkdir()
                    made.append(folder)
                done.append(rel)
                put(rel, _to_crlf(text) if now and "\r\n" in now else text)
                result["created" if now is None else "changed"].append(rel)
        except OSError as exc:
            stuck = []
            for rel in reversed(done):
                try:
                    put(rel, prior[rel])
                except OSError:
                    stuck.append(rel)
            for folder in reversed(made):
                try:
                    os.rmdir(folder)
                except OSError:
                    log.debug("Kept folder %s", folder)
            state_of = f"Could not put back: {', '.join(stuck)}" if stuck else "Nothing was changed"
            raise ProjectFilesError(f"Could not write the files ({exc.strerror or exc}). {state_of}.", stuck) from exc
    for rel in done:
        _announce_change(project, proj.root, targets[rel][0])
    return result


async def create_project(path: str, name: str, config=None) -> dict:
    """Make a new, empty, read-write project folder the operator named, and register it."""
    from graph.plugins.host import HOST
    from tools.onboard_tools import _hard_refusal, _name_collision, _register

    folder = Path(path).expanduser()
    if not path.strip() or not folder.is_absolute():
        raise ProjectFilesError("Give the folder's full path, starting with / or ~")
    target = folder.resolve()
    if refusal := _hard_refusal(target):
        raise ProjectFilesError(f"That folder can't be used: {refusal}")
    live = HOST.config() if HOST.config is not None else config
    if _name_collision(live, name, target) or any(p["name"] == name and Path(p["path"]) != target for p in projects(live)):
        raise ProjectFilesError(f"There is already a project named {name}. Choose another name.")
    existed = target.is_dir()
    if (existed and any(target.iterdir())) or (target.exists() and not existed):
        raise ProjectFilesError("That folder already has something in it. Choose a new one, or pick it as a project.")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProjectFilesError(f"Could not make the folder: {exc.strerror or exc}") from exc
    done = await _register(live, target=target, project_name=name, write=True, github="", default_branch="main")
    if done.status == "error":
        if not existed:
            target.rmdir()
        raise ProjectFilesError(f"Could not add the project: {done.error}")
    return {"name": name, "path": str(target)}


def suggested_root(config=None) -> str:
    """Where new projects go: the operator's onboarding folder, else ``~/code``."""
    from graph.plugins.host import HOST

    live = HOST.config() if HOST.config is not None else config
    return (getattr(live, "onboarding_root", "") or "").strip() or "~/code"


def approval_gate(project: str, config=None):
    """``approve`` for :func:`write_files` from an agent tool: honours ``write_requires_approval``."""
    from graph.plugins.host import HOST
    from tools.fs_tools import ask_before_write

    live = HOST.config() if HOST.config is not None else config

    def approve(paths: list[str]) -> str | None:
        return ask_before_write(live, project, ", ".join(paths), "Approve replacing existing files?")

    return approve
