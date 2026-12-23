"""Private, best-effort journal for the agent's own project file tools.

The caller holds the Code editor's per-target lock across record_write. A separate
lock serializes manifest updates (parallel tools can touch different files) and
pruning. Neither operator saves nor failed writes go through the commit path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

from infra.paths import atomic_write, instance_paths
from tools.fs_view import MAX_RESPONSE_BYTES, open_regular
from tools.session import _session_id_from

if TYPE_CHECKING:
    from tools.fs_tools import ProjectRegistry

log = logging.getLogger(__name__)
_MAX_TURNS = 20
_MAX_BYTES = 64 * 1024 * 1024
_MAX_PREVIEW_CHARS = 8_000_000  # one base64 JPEG
_PICK = re.compile(r"^--- AGENT_BROWSER_PAGE_CONTENT nonce=([0-9a-f]{32}) origin=preview ---$", re.M)
_PreviewBefore = tuple[str, str] | tuple[str, str, str, str]
_LOCK = threading.Lock()
_ABSENT = "absent"
COMMAND_RUNNING = "A command was still running after the turn and may change files later."
_REASONS = {
    "run_command": "Commands run with run_command can change files that undo does not track.",
    "delegate_to": "Delegates can change files that undo does not track.",
    "execute_code": "Code run with execute_code can change files that undo does not track.",
    "plugin_write_file": "Files written with plugin_write_file are not tracked by undo.",
    "develop_plugin": "The coding delegate started by develop_plugin can change files that undo does not track.",
    "coder_solve": "The coding delegate used by coder_solve can change files that undo does not track.",
    "run_workflow": "Workflow steps can run code and delegates that change files undo does not track.",
}
# Journaling failures whose marker could not reach disk, keyed by (session, turn).
# Merged into every read so undo never claims more than it recorded.
_MEMORY: dict[tuple[str, str], dict] = {}
_MEMORY_LIMIT = 256


def _operator_message(state: Any):
    if not isinstance(state, dict) or not (state.get("session_id") or "").strip():
        return None
    for message in reversed(state.get("messages") or []):
        if getattr(message, "type", None) != "human":
            continue
        stamps = message.additional_kwargs
        # Foreground delegate_to also appends synthetic HumanMessages to the room.
        if stamps.get("steered") or stamps.get("lc_source") == "room":
            continue
        return message
    return None


def turn_key(state: Any) -> tuple[str, str] | None:
    """The latest operator message, never an earlier turn if that message lacks an id."""
    message = _operator_message(state)
    if message is None:
        return None
    session = _session_id_from(state)
    return (session, message.id) if session and message.id and message.id.strip() else None


def _safe(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _root() -> Path:
    return instance_paths().instance_root.resolve() / "turn-undo"


def _directory(session: str, turn: str, registry: ProjectRegistry | None = None) -> Path:
    root = _root()
    directory = root / _safe(session) / _safe(turn)
    # Neither opaque ids nor pre-existing links may redirect a snapshot into a project.
    if directory.resolve() != directory:
        raise OSError("Unexpected link in undo journal")
    if registry is not None:
        for name in registry.names():
            project = registry.get(name).root
            if root.is_relative_to(project) or project.is_relative_to(root):
                raise OSError("Undo journal overlaps a project")
    return directory


def _read(directory: Path) -> dict:
    with open_regular(directory / "manifest.json") as stream:
        return json.load(stream)


def _turn_task() -> str:
    """The A2A task id of the turn in flight (``a2a.task_id``, bound by the executor), or "".

    The console keeps this id on the turn's persisted messages, so the chat pairs a journal
    turn with its transcript turn by identity, never by what the turn did."""
    try:
        from graph.middleware.request_context import current_request_metadata

        return str(current_request_metadata().get("a2a.task_id") or "").strip()
    except Exception:
        return ""


def _current(directory: Path, turn: str, project: str) -> dict:
    try:
        manifest = _read(directory)
    except FileNotFoundError:
        manifest = {"turn": turn, "at": time.time(), "project": project, "files": {}, "unrecorded": []}
    # First writer wins: a turn keeps the task that started journaling it.
    if not manifest.get("task") and (task := _turn_task()):
        manifest["task"] = task
    return manifest


def _prepare(directory: Path) -> None:
    for path in (directory.parent.parent, directory.parent, directory):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            path.chmod(0o700)


def _save(directory: Path, manifest: dict) -> None:
    atomic_write(directory / "manifest.json", json.dumps(manifest), mode=0o600)
    _prune(directory.parent.parent)


def _children(parent: Path):
    """Only descend into our own hashed directories, never links or junctions."""
    if not parent.is_dir() or parent.resolve() != parent:
        return
    for child in parent.iterdir():
        if len(child.name) != 64 or child.name.strip("0123456789abcdef"):
            continue
        info = child.lstat()
        if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            yield child


def _prune(root: Path, *, reserve: int = 0) -> int:
    """Count shared command snapshots once. Evict spare baselines before actual turns."""
    kept = []
    blobs = {}
    references = Counter()
    total = 0
    for session in _children(root):
        turns = []
        cache = session / "baseline"
        if cache.is_dir() and cache.resolve() == cache:
            with os.scandir(cache) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        blobs[cache / entry.name] = info.st_size
                        total += info.st_size
        for directory in _children(session):
            try:
                manifest = _read(directory)
                at = float(manifest["at"])
                refs = [cache / e["blob"] for e in manifest["files"].values() if "blob" in e]
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                # Incomplete turns count against the budget but expire first.
                at, refs = 0, []
            size = sum(f.lstat().st_size for f in directory.iterdir())
            turns.append((at, directory, size, refs))
        turns.sort(reverse=True)
        for _, directory, _, _ in turns[_MAX_TURNS:]:
            shutil.rmtree(directory)
        for item in turns[:_MAX_TURNS]:
            kept.append(item)
            total += item[2]
            references.update(item[3])
    # A speculative baseline may displace other spare copies, never a real turn.
    if total + reserve > _MAX_BYTES:
        for path, size in blobs.items():
            if not references[path]:
                path.unlink()
                total -= size
                if total + reserve <= _MAX_BYTES:
                    break
    for _, directory, size, refs in sorted(kept):
        if total <= _MAX_BYTES:
            break
        shutil.rmtree(directory)
        total -= size
        for path in refs:
            references[path] -= 1
            if not references[path] and path in blobs:
                path.unlink()
                total -= blobs[path]
    return _MAX_BYTES - total


def _blob(directory: Path, digest: str) -> Path:
    cache = directory.parent / "baseline"
    if len(digest) != 64 or digest.strip("0123456789abcdef") or cache.resolve() != cache:
        raise OSError("Invalid undo baseline")
    path = cache / digest
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("Unsafe undo baseline")
    return path


def baseline_ids(key: tuple[str, str], registry: ProjectRegistry) -> tuple[Path, set[str]]:
    """Check for evicted snapshots before trusting the stat index."""
    with _LOCK:
        session = _directory(*key, registry).parent
        cache = session / "baseline"
        if cache.resolve() != cache:
            raise OSError("Unexpected link in undo journal")
        return session, set(os.listdir(cache)) if cache.is_dir() else set()


def store_baselines(key: tuple[str, str], registry: ProjectRegistry, copies: dict[str, tuple[str, int]]) -> set[str]:
    """Populate a private session pool. Only a changed file pins its blob to a turn."""
    with _LOCK:
        directory = _directory(*key, registry)
        cache = directory.parent / "baseline"
        if cache.resolve() != cache:
            raise OSError("Unexpected link in undo journal")
        _prepare(cache)
        reserve = sum(size for _, size in copies.values() if size <= _MAX_BYTES)
        remaining = _prune(directory.parent.parent, reserve=reserve)
        for digest, (text, size) in copies.items():
            if size <= remaining and not (cache / digest).exists():
                atomic_write(cache / digest, text, mode=0o600)
                remaining -= size
        return set(os.listdir(cache))


def name_list(names: Iterable[str], limit: int = 3) -> str:
    """A reason names a few paths and counts the rest, so it stays readable."""
    names = list(names)
    shown = ", ".join(names[:limit])
    return f"{shown} and {len(names) - limit} more" if len(names) > limit else shown


def _add_warning(warnings: list[dict], warning: dict) -> bool:
    """Prefer the running warning across commands, keeping all path and limit details."""
    if warning in warnings:
        return False
    if warning["tool"] == "run_command":
        generic = {"tool": "run_command", "reason": _REASONS["run_command"]}
        running = {"tool": "run_command", "reason": COMMAND_RUNNING}
        if warning == generic and running in warnings:
            return False
        if warning == running and generic in warnings:
            warnings.remove(generic)
    warnings.append(warning)
    return True


def begin_command(key: tuple[str, str], registry: ProjectRegistry, project: str) -> str:
    """Leave durable evidence of an unfinished command before the shell can write."""
    pending = uuid4().hex
    with _LOCK:
        directory = _directory(*key, registry)
        manifest = _current(directory, key[1], project)
        manifest.setdefault("pending_commands", []).append(pending)
        _prepare(directory)
        _save(directory, manifest)
        if not directory.exists():
            raise OSError("Undo journal size limit reached.")
    return pending


def modes_differ(left: int | None, right: int | None) -> bool:
    """Older journals lack modes. Only known bits can establish a conflict."""
    return left is not None and right is not None and left != right


def record_command(key: tuple[str, str], registry: ProjectRegistry, project: str,
                   changes: dict[str, dict], warnings: list[str], *, pending: str | None = None) -> None:
    """Merge a scan delta in one manifest write, preserving the first touch and any gaps."""
    session, turn = key
    with _LOCK:
        directory = _directory(session, turn, registry)
        manifest = _current(directory, turn, project)
        # Retire only this command, atomically with its delta. Other commands can
        # finish out of order, and a pruned manifest may have been recreated.
        if pending in manifest.get("pending_commands", ()):
            manifest["pending_commands"].remove(pending)
            if not manifest["pending_commands"]:
                del manifest["pending_commands"]
        for rel, delta in changes.items():
            token = _safe(project + "\0" + rel)
            entry = manifest["files"].setdefault(token, {"project": project, "path": rel})
            entry.pop("undone", None)
            # Recompute eligibility from the merged entry, including earlier conflicts.
            entry.pop("captured_during_command", None)
            # Only a delta that carries revisions can show an outside change between captures;
            # a reason-only delta has nothing to compare and must not invent a conflict.
            if delta.get("changed") or ("last_revision" in entry and "prior_revision" in delta
                                        and (entry["last_revision"] != delta["prior_revision"]
                                             or modes_differ(entry.get("last_mode"), delta.get("prior_mode")))):
                entry["changed"] = True
            if "reason" in entry:
                continue
            if "reason" in delta:
                entry["reason"] = delta["reason"]
                continue
            if "prior_revision" not in entry:
                if digest := delta.get("blob"):
                    try:
                        _blob(directory, digest)
                    except OSError:
                        entry["reason"] = "The prior copy is unavailable in the undo journal."
                        continue
                    entry["blob"] = digest
                entry["prior_revision"] = delta["prior_revision"]
                entry["prior_mode"] = delta.get("prior_mode")
            entry["last_revision"] = delta["last_revision"]
            entry["last_mode"] = delta.get("last_mode")
            if not entry.get("changed"):
                entry["captured_during_command"] = True
        missed = [entry["path"] for entry in manifest["files"].values()
                  if entry["project"] == project and entry["path"] in changes and entry.get("reason")]
        if missed:
            warnings.append("Command changes could not be captured: " + name_list(missed) + ".")
        for reason in warnings:
            _add_warning(manifest["unrecorded"], {"tool": "run_command", "reason": reason})
        try:
            _prepare(directory)
            _save(directory, manifest)
            if directory.exists():
                return
            reason = "Undo journal size limit reached."
        except Exception:
            log.warning("Could not save command undo manifest", exc_info=True)
            reason = "Could not save command changes to the undo journal."
        # A later direct edit must not claim a failed command's output as its prior.
        blocked = {token: {"project": project, "path": entry["path"], "reason": reason}
                   for token, entry in manifest["files"].items()
                   if entry["project"] == project and entry["path"] in changes}
        manifest["unrecorded"].append({"tool": "run_command", "reason": reason})
        _remember(key, {**manifest, "files": blocked})


def _before(target: Path) -> tuple[str | None, str | None, int | None]:
    """Bound the prior read and retain the exact UTF-8 bytes (including CRLF)."""
    from tools.code_workspace import pinned_directory, revision

    try:
        with pinned_directory(target.parent) as parent:
            leaf = target if parent is None else Path(target.name)
            if target.resolve() != target:
                raise OSError("File changed during snapshot")
            with open_regular(leaf, dir_fd=parent) as stream:
                # Another name for the same file could be a protected path.
                info = os.fstat(stream.fileno())
                if info.st_nlink > 1:
                    raise OSError("Cannot safely snapshot a file with multiple hard links")
                data = stream.read(MAX_RESPONSE_BYTES + 1)
    except FileNotFoundError:
        return _ABSENT, None, None
    mode = stat.S_IMODE(info.st_mode)
    if len(data) > MAX_RESPONSE_BYTES:
        return None, None, mode
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, None, mode
    return revision(target, text), text, mode


def _written_mode(target: Path) -> int:
    """Inspect only the mode after an agent write, under the same fence as the prior read."""
    from tools.code_workspace import pinned_directory

    with pinned_directory(target.parent) as parent:
        leaf = target if parent is None else Path(target.name)
        info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unsafe file after write")
        return stat.S_IMODE(info.st_mode)


def _capture(entry: dict, path: str, target: Path, content: str | None) -> str | None:
    """Prepare metadata in memory. Only the first eligible touch needs a snapshot."""
    # code_workspace imports the underlying fs_tools writer and lock.
    from tools.code_workspace import hidden, revision

    entry.pop("undone", None)
    if hidden(entry["path"]) or hidden(path.strip()) or hidden(target.as_posix()):
        # A secret alias can surface after the first write. Revoke that snapshot.
        entry.pop("prior_revision", None)
        entry.pop("blob", None)
        entry.pop("last_revision", None)
        entry.pop("prior_mode", None)
        entry.pop("last_mode", None)
        entry["reason"] = "Secret-like path or Git metadata."
    if "reason" in entry:
        return None  # An excluded path stays excluded for the entire turn.

    try:
        before, prior, mode = _before(target)
    except OSError:
        log.warning("Could not read prior file for undo", exc_info=True)
        before, prior, mode = None, None, None
        entry["reason"] = "Could not read the prior file safely."
    if "last_revision" in entry and (entry["last_revision"] != before or modes_differ(entry.get("last_mode"), mode)):
        entry["changed"] = True
    # The writer preserves bytes verbatim. Re-reading after the write could
    # attribute a racing external editor's save to the agent.
    after = _ABSENT if content is None else revision(target, content)
    if before is None or after is None:
        entry.setdefault("reason", "Binary, mixed line endings, or outside Code editor size limits.")
        return None
    entry["last_revision"] = after
    if "prior_revision" not in entry:
        entry["prior_revision"] = before
        entry["prior_mode"] = mode
        return prior
    return None


def _merge(manifest: dict, marker: dict) -> dict:
    """Fold a failure marker in. Its paths stay excluded, whatever the disk says."""
    if not manifest.get("task") and marker.get("task"):
        manifest["task"] = marker["task"]
    for warning in marker["unrecorded"]:
        _add_warning(manifest["unrecorded"], warning)
    for token, blocked in marker["files"].items():
        entry = manifest["files"].setdefault(token, dict(blocked))
        entry["reason"] = blocked["reason"]
        entry.pop("undone", None)
    return manifest


def _remember(key: tuple[str, str], marker: dict) -> None:
    """Caller holds _LOCK. Bounded, oldest first: this only lives for the process."""
    _merge(_MEMORY.setdefault(key, {**marker, "files": {}, "unrecorded": []}), marker)
    while len(_MEMORY) > _MEMORY_LIMIT:
        del _MEMORY[min(_MEMORY, key=lambda k: _MEMORY[k]["at"])]


def _mark_incomplete(key: tuple[str, str], project: str, marker: dict) -> None:
    """Persist a failure marker, else keep it in memory. Never raises."""
    session, turn = key
    try:
        with _LOCK:
            directory = _directory(session, turn)
            manifest = _merge(_current(directory, turn, project), marker)
            _prepare(directory)
            _save(directory, manifest)
        return
    except Exception:
        log.warning("Could not save undo failure marker; keeping it in memory", exc_info=True)
    try:
        with _LOCK:
            _remember(key, marker)
    except Exception:
        log.warning("Could not remember undo failure marker", exc_info=True)


def _failed_write(key: tuple[str, str], project: str, token: str | None, rel: str) -> None:
    reason = f"Undo could not record a change to {rel}."
    files = {token: {"project": project, "path": rel, "reason": reason}} if token else {}
    marker = {
        "turn": key[1], "task": _turn_task(), "at": time.time(), "project": project, "files": files,
        "unrecorded": [{"tool": "undo_journal", "reason": reason}],
    }
    _mark_incomplete(key, project, marker)


def _preview_before(project: str, root: Path, state: Any) -> _PreviewBefore | None:
    """Optional, outside the manifest lock. Browser failure must never affect undo."""
    try:
        from graph.plugin_services import get_service

        capture = get_service("agent_browser.preview_before")
        if capture:
            from graph.message_blocks import text_of

            # Only pass an opaque nonce to the browser service, never the
            # message or page text. A stale second pick still counts.
            picks = _PICK.findall(text_of(_operator_message(state)))
            return capture(project, root, picks[0]) if len(picks) == 1 else capture(project, root)
    except Exception:
        log.debug("Preview unavailable before edit", exc_info=True)
    return None


def _preview_path(directory: Path, project: str) -> Path:
    # A direct child so both count and byte pruning include the pair. Keep image
    # data out of the manifests read by list_turns and every pruning pass.
    return directory / f"preview-{_safe(project)}.json"


def _record_preview(directory: Path, manifest: dict, project: str, path: str,
                    before: _PreviewBefore | None) -> None:
    previews = manifest.get("previews", {})
    if before and project not in previews:
        binding, image = before[:2]
        if not isinstance(binding, str) or not isinstance(image, str) or not 0 < len(image) <= _MAX_PREVIEW_CHARS:
            raise ValueError("Invalid Preview baseline")
        pair = {"mode": "page", "before": image}
        # Both baselines together fit the existing one-image budget. Keep the
        # page for a missing element, even after a successful check and more edits.
        if len(before) == 4:
            crop, pick = before[2:]
            if (isinstance(crop, str) and 0 < len(crop) <= _MAX_PREVIEW_CHARS - len(image)
                    and isinstance(pick, str) and re.fullmatch("[0-9a-f]{32}", pick)):
                pair.update(crop_before=crop, pick=pick)
        atomic_write(_preview_path(directory, project), json.dumps(pair), mode=0o600)
        previews[project] = {"binding": binding}
        manifest["previews"] = previews
    if project in previews:
        previews[project].update(path=path, written=time.monotonic_ns())


def preview_for_turn(key: tuple[str, str], project: str, registry: ProjectRegistry,
                     *, expected: int | None = None, after: str | None = None, mode: str = "page",
                     background_guard: Callable[[], bool] | None = None) -> dict:
    """Read the private JPEG pair, optionally completing it for exactly the edit observed.

    A later edit invalidates the previous after image, never the original before.
    Missing/pruned turns are never recreated by a late browser response.
    Background captures fill gaps only. Recheck their guard under the journal
    lock because a timed-out worker may still be waiting to commit.
    """
    with _LOCK:
        directory = _directory(*key, registry)
        manifest = _read(directory)
        edit = manifest.get("previews", {}).get(project)
        if not edit or key in _MEMORY or any(
            e.get("reason") or e.get("undone") for e in manifest["files"].values() if e["project"] == project
        ):
            raise FileNotFoundError("No eligible Preview edit")
        path = _preview_path(directory, project)
        with open_regular(path) as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > 2 * _MAX_PREVIEW_CHARS + 1024:
                raise ValueError("Invalid Preview pair")
            pair = json.load(stream)
        if after is not None:
            if not 0 < len(after) <= _MAX_PREVIEW_CHARS:
                raise ValueError("Invalid Preview capture")
            if edit["written"] != expected:
                raise ValueError("Preview edit changed during capture")
            if background_guard is not None and pair.get("written") == expected and pair.get("after"):
                raise ValueError("Preview already captured")
            # Keep the on-disk before/after in the same mode. A subsequent
            # check can switch back if this edit moved or removed the element.
            previous = pair.get("mode", "page")
            if mode != previous:
                if mode not in ("crop", "page") or not pair.get(f"{mode}_before"):
                    raise ValueError("Missing Preview baseline")
                pair[f"{previous}_before"] = pair["before"]
                pair["before"] = pair.pop(f"{mode}_before")
            pair.update(mode=mode, after=after, written=edit["written"])
            encoded = json.dumps(pair)
            if background_guard is not None:
                # A background image must never evict a turn or its redo records.
                growth = max(0, len(encoded) - size)
                if _prune(directory.parent.parent, reserve=growth) < growth or not path.is_file():
                    raise ValueError("No room for Preview capture")
                if not background_guard():
                    raise ValueError("Preview capture expired")
            atomic_write(path, encoded, mode=0o600)
            if background_guard is None:
                _prune(directory.parent.parent)
            if not path.is_file():
                raise FileNotFoundError("Preview pruned")
        return {**edit, "before": pair["before"], "mode": pair.get("mode", "page"),
                "pick": pair.get("pick"), "page_before": pair.get("page_before", pair["before"]),
                "crop_before": pair.get("crop_before", pair["before"]) if pair.get("pick") else None,
                "after": pair.get("after") if pair.get("written") == edit["written"] else None}


@contextmanager
def record_write(
    state: Any, registry: ProjectRegistry, project: str, path: str, target: Path, content: str | None,
):
    """Wrap one verbatim replacement (or unlink for None). Never swallow its errors.

    Any journaling failure makes the turn incomplete and the path not_undoable for
    the rest of the turn, so a later write can't record the agent's own edit as prior.
    """
    key = token = before = None
    rel = path
    failed = False
    try:
        key = turn_key(state)
    except Exception:
        log.warning("Could not identify turn for undo journal", exc_info=True)
    try:
        if key:
            session, turn = key
            rel = target.relative_to(registry.get(project).root).as_posix()
            token = _safe(project + "\0" + rel)
            directory = _directory(session, turn, registry)
            with _LOCK:
                files = _current(directory, turn, project)["files"]
                first = not any(e["project"] == project for e in files.values())
                entry = files.get(token, {"project": project, "path": rel})
                blocked = _MEMORY.get(key, {}).get("files", {}).get(token)
            if blocked:
                entry["reason"] = blocked["reason"]
            prior = _capture(entry, path, target, content)
            if entry.get("changed") or entry.get("reason"):
                entry.pop("captured_during_command", None)
            if first and not entry.get("reason"):
                before = _preview_before(project, registry.get(project).root, state)
    except Exception:
        log.warning("Could not prepare undo journal", exc_info=True)
        failed = True

    yield

    if not key:
        return
    if failed:
        _failed_write(key, project, token, rel)
        return
    try:
        if not entry.get("reason"):
            entry["last_mode"] = None if content is None else _written_mode(target)
        with _LOCK:
            # Merge other paths written concurrently. The caller still holds
            # _edit_lock for this one, so its original snapshot cannot change.
            manifest = _current(directory, turn, project)
            _prepare(directory)
            snapshot = directory / token
            # Unsupported later writes disqualify undo but leave the first
            # snapshot and last known revision intact.
            if "prior_revision" not in entry:
                snapshot.unlink(missing_ok=True)
            elif prior is not None:
                atomic_write(snapshot, prior, mode=0o600)
            # Parallel first writes may both have captured a baseline. Only the
            # first committed write can supply it, even if its capture failed.
            if before and any(e["project"] == project for e in manifest["files"].values()):
                before = None
            manifest["files"][token] = entry
            try:
                _record_preview(directory, manifest, project, rel, before)
            except Exception:
                log.warning("Could not record Preview baseline", exc_info=True)
            _save(directory, manifest)
    except Exception:
        log.warning("Could not record file edit for undo", exc_info=True)
        _failed_write(key, project, token, rel)


def note_unrecorded(
    state: Any, tool: str, project: str = "", registry: ProjectRegistry | None = None, *, reason: str = "",
) -> None:
    """One warning per writer kind, even when it was the only tool in the turn.

    A note that can't reach disk is kept in memory, so the turn still reads incomplete.
    """
    try:
        key = turn_key(state)
        if not key:
            return
        warning = {"tool": tool, "reason": reason or _REASONS.get(tool) or f"{tool} can change files that undo does not track."}
    except Exception:
        log.warning("Could not note unrecorded writer for undo", exc_info=True)
        return
    try:
        if registry is None:
            from tools.fs_tools import live_project_registry

            registry = live_project_registry()
        session, turn = key
        with _LOCK:
            directory = _directory(session, turn, registry)
            manifest = _current(directory, turn, project)
            if _add_warning(manifest["unrecorded"], warning):
                _prepare(directory)
                _save(directory, manifest)
    except Exception:
        log.warning("Could not note unrecorded writer for undo", exc_info=True)
        marker = {"turn": key[1], "task": _turn_task(), "at": time.time(), "project": project, "files": {},
                  "unrecorded": [warning]}
        try:
            with _LOCK:
                _remember(key, marker)
        except Exception:
            log.warning("Could not remember unrecorded writer for undo", exc_info=True)


def _paths(manifest: dict) -> tuple[str, dict]:
    """Qualify mixed turns so equal relative paths in two projects stay distinct."""
    files = manifest["files"].values()
    projects = {entry["project"] for entry in files}
    if len(projects) <= 1:
        return next(iter(projects), manifest["project"]), {entry["path"]: entry for entry in files}
    return "", {quote(entry["project"], safe="") + "/" + entry["path"]: entry for entry in files}


def _summary(manifest: dict) -> dict:
    project, files = _paths(manifest)
    warnings = manifest["unrecorded"].copy()
    if manifest.get("pending_commands"):
        _add_warning(warnings, {"tool": "run_command", "reason": _REASONS["run_command"]})
    result = {
        "turn": manifest["turn"], "task": manifest.get("task") or None, "at": manifest["at"], "project": project,
        "paths": [], "not_undoable": [], "changed_during_turn": [], "captured_during_command": [],
        "unrecorded": warnings, "undone_paths": [], "redoable": False,
    }
    for path, entry in files.items():
        if entry.get("reason"):
            result["not_undoable"].append({"path": path, "reason": entry["reason"]})
        else:
            result["paths"].append(path)
        if entry.get("changed"):
            result["changed_during_turn"].append(path)
        # Older manifests and merged failure markers can still carry a stale
        # capture flag. load_turn also passes these entries directly to restore.
        if entry.get("changed") or entry.get("reason"):
            entry.pop("captured_during_command", None)
        elif entry.get("captured_during_command"):
            result["captured_during_command"].append(path)
        if entry.get("undone"):
            result["undone_paths"].append(path)
    # Whether preview_for_turn can serve a before/after pair (the chat asks only then).
    result["preview"] = bool(project) and project in (manifest.get("previews") or {}) and not any(
        e.get("reason") or e.get("undone") for e in manifest["files"].values() if e["project"] == project
    )
    return result


def list_turns(session: str) -> list[dict]:
    """Newest first. Read only the manifests, never file content."""
    with _LOCK:
        manifests = {}
        try:
            for directory in _children(_root() / _safe(session)):
                try:
                    manifest = _read(directory)
                    manifests[manifest["turn"]] = manifest
                except (OSError, ValueError, KeyError, TypeError):
                    log.warning("Skipping incomplete undo manifest", exc_info=True)
        except OSError:
            log.warning("Could not list undo journal", exc_info=True)
        for (owner, turn), marker in _MEMORY.items():
            if owner == session:
                manifests[turn] = _merge(manifests.get(turn) or _blank(marker), marker)
        turns = [_summary(manifest) for manifest in manifests.values()]
        # A redo record lives on the newest turn of its undo but covers every turn it unmarks.
        covered = {mark[0] for manifest in manifests.values()
                   for record in (manifest.get("redo") or {}).values() for mark in record.get("marks", ())}
        for row in turns:
            row["redoable"] = row["turn"] in covered
        return sorted(turns, key=lambda row: row["at"], reverse=True)


def _blank(marker: dict) -> dict:
    return {**marker, "files": {}, "unrecorded": []}


def _load(session: str, turn: str) -> tuple[Path | None, dict]:
    """Caller holds _LOCK. Disk manifest merged with any in-memory failure marker."""
    marker = _MEMORY.get((session, turn))
    try:
        directory = _directory(session, turn)
        manifest = _read(directory)
    except OSError:
        if marker is None:
            raise
        return None, _merge(_blank(marker), marker)
    if marker is not None:
        _merge(manifest, marker)
    return directory, manifest


def load_turn(session: str, turn: str) -> dict:
    """As list_turns, plus files keyed by path. prior is bytes or None for absent.

    Only paths in "paths" are candidates for undo. A later unsupported write
    leaves the original in "files" with a reason and the last known revision.
    prior_revision and last_revision use "absent" for a missing file. Unknown
    or pruned turns (and incomplete snapshots) raise FileNotFoundError.
    """
    with _LOCK:
        directory, manifest = _load(session, turn)
        result = _summary(manifest)
        files = result["files"] = {}
        _, entries = _paths(manifest)
        for path, entry in entries.items():
            if entry.get("reason") and "prior_revision" not in entry:
                continue
            prior = None
            if entry["prior_revision"] != _ABSENT:
                snapshot = (_blob(directory, entry["blob"]) if "blob" in entry
                            else directory / _safe(entry["project"] + "\0" + entry["path"]))
                with open_regular(snapshot) as stream:
                    prior = stream.read(MAX_RESPONSE_BYTES + 1)
                if len(prior) > MAX_RESPONSE_BYTES:
                    raise ValueError("Invalid undo snapshot")
            files[path] = {**entry, "prior": prior}
        return result


def mark_undone(session: str, turn: str, paths: Iterable[str], *, created_modes: dict[str, int] | None = None) -> None:
    """Persist successful restores only. Repeating a mark is harmless."""
    with _LOCK:
        directory = _directory(session, turn)
        manifest = _read(directory)
        if (session, turn) in _MEMORY:
            _merge(manifest, _MEMORY[(session, turn)])
        _, entries = _paths(manifest)
        for path in entries.keys() & set(paths):
            if not entries[path].get("reason"):
                entries[path]["undone"] = True
        # A recreated file's default permissions weren't known when undo saved
        # its redo record. Compare against what the open descriptor reported.
        for token, mode in (created_modes or {}).items():
            record = manifest.get("redo", {}).get(token)
            if record is not None:
                record["wrote_mode"] = mode
        _save(directory, manifest)


def mark_redone(session: str, turn: str, paths: Iterable[str]) -> None:
    """Clear ``undone`` after a redo, so the turn can be undone again."""
    with _LOCK:
        directory = _directory(session, turn)
        manifest = _read(directory)
        if (session, turn) in _MEMORY:
            _merge(manifest, _MEMORY[(session, turn)])
        _, entries = _paths(manifest)
        for path in entries.keys() & set(paths):
            entries[path].pop("undone", None)
        _save(directory, manifest)


# ── redo records ─────────────────────────────────────────────────────────────────
# Before undo writes, it saves the bytes and mode it replaces (or "absent") as a redo
# record on the newest turn of its range. ``wrote`` and ``saved`` are the revisions undo
# writes and replaces, each paired with its corresponding mode. ``marks`` holds the
# (turn, manifest path) pairs the undo marked. The bytes live beside the manifest as
# ``redo-<token>`` so the 64 MiB cap and turn retention count and prune them with the turn.
# A new operator message expires every record in the session (``expire_redo``).
_MAX_REDO_FILE_BYTES = MAX_RESPONSE_BYTES
# Room left for the manifest growth the records themselves cause.
_REDO_MARGIN = 64 * 1024
REDO_SECRET = "Secret-like path or Git metadata: its bytes are never saved for redo."
REDO_TOO_LARGE = "Larger than the undo journal's per-file limit, so it can't be redone."
REDO_JOURNAL_FULL = "Undo journal size limit reached, so it can't be redone."
REDO_NOT_SAVED = "Could not save a redo copy in the undo journal."


def _redo_blob(directory: Path, token: str) -> Path:
    if len(token) != 64 or token.strip("0123456789abcdef"):
        raise OSError("Invalid redo record")
    return directory / f"redo-{token}"


def _drop_records(directory: Path, manifest: dict, tokens: Iterable[str] | None = None) -> bool:
    records = manifest.get("redo") or {}
    dropped = False
    for token in list(records if tokens is None else tokens):
        if records.pop(token, None) is not None:
            dropped = True
            _redo_blob(directory, token).unlink(missing_ok=True)
    return dropped


def save_redo(session: str, turn: str, items: list[dict], registry: ProjectRegistry | None = None) -> dict[str, str]:
    """Save redo records for one undo. Returns ``{name: reason}`` for each item NOT saved.

    Each item supplies name, project, path, wrote, wrote_mode, saved, saved_mode, text
    and marks. Text is None for a file absent before undo. Never raises, so even a
    failed redo snapshot leaves undo available.
    """
    from tools.code_workspace import hidden

    reasons: dict[str, str] = {}
    keep = []
    for item in items:
        data = None if item["text"] is None else item["text"].encode("utf-8")
        if hidden(item["path"]) or hidden(item["name"]):
            reasons[item["name"]] = REDO_SECRET
        elif data is not None and len(data) > _MAX_REDO_FILE_BYTES:
            reasons[item["name"]] = REDO_TOO_LARGE
        else:
            keep.append((item, data))
    if not keep:
        return reasons
    written: list[Path] = []
    try:
        with _LOCK:
            directory = _directory(session, turn, registry)
            manifest = _read(directory)
            if (session, turn) in _MEMORY:
                _merge(manifest, _MEMORY[(session, turn)])
            reserve = sum(len(data or b"") for _, data in keep)
            remaining = _prune(directory.parent.parent, reserve=reserve) - _REDO_MARGIN
            if not directory.exists():
                raise OSError("Undo journal pruned the turn")
            records = manifest.setdefault("redo", {})
            for item, data in keep:
                size = len(data or b"")
                if size > remaining:
                    reasons[item["name"]] = REDO_JOURNAL_FULL
                    continue
                token = redo_token(item["project"], item["path"])
                _drop_records(directory, manifest, [token])
                if data is not None:
                    blob = _redo_blob(directory, token)
                    atomic_write(blob, item["text"], mode=0o600)
                    written.append(blob)
                    remaining -= size
                records[token] = {
                    "project": item["project"], "path": item["path"], "seq": time.time_ns(),
                    "wrote": item["wrote"], "saved": item["saved"], "stored": data is not None,
                    "wrote_mode": item.get("wrote_mode"), "saved_mode": item.get("saved_mode"),
                    "marks": [list(mark) for mark in item["marks"]],
                }
            manifest.pop("redo_expired", None)
            _save(directory, manifest)
            if not directory.exists():
                raise OSError("Undo journal size limit reached.")
            # A fresh undo renews the offer for every turn it covers, not only the newest.
            for other in {mark[0] for item, _ in keep for mark in item["marks"]} - {turn}:
                _clear_expired(session, other)
    except Exception:
        log.warning("Could not save redo records", exc_info=True)
        for blob in written:
            blob.unlink(missing_ok=True)
        for item, _ in keep:
            reasons.setdefault(item["name"], REDO_NOT_SAVED)
    return reasons


def _clear_expired(session: str, turn: str) -> None:
    try:
        directory = _directory(session, turn)
        manifest = _read(directory)
        if manifest.pop("redo_expired", None) is not None:
            _save(directory, manifest)
    except (OSError, ValueError):
        log.debug("Could not renew the redo offer of %s", turn, exc_info=True)


def load_redo(session: str) -> tuple[list[dict], set[str]]:
    """(live records with ``turn`` and ``data``, turns whose records expired). Never pruned turns.

    ``data`` is the saved bytes, None for "absent" or for a copy that is no longer readable
    (the restore then refuses it because the saved copy is missing).
    """
    records: list[dict] = []
    expired: set[str] = set()
    with _LOCK:
        for directory in _children(_root() / _safe(session)):
            try:
                manifest = _read(directory)
                turn = manifest["turn"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if manifest.get("redo_expired"):
                expired.add(turn)
            for token, record in (manifest.get("redo") or {}).items():
                data = None
                if record.get("stored"):
                    try:
                        with open_regular(_redo_blob(directory, token)) as stream:
                            data = stream.read(_MAX_REDO_FILE_BYTES + 1)
                        if len(data) > _MAX_REDO_FILE_BYTES:
                            data = None
                    except OSError:
                        data = None
                records.append({**record, "turn": turn, "token": token, "data": data})
    return records, expired


def drop_redo(session: str, turn: str, tokens: Iterable[str]) -> None:
    """Remove redo records (and their bytes) a redo consumed or an undo could not complete."""
    with _LOCK:
        directory = _directory(session, turn)
        manifest = _read(directory)
        if (session, turn) in _MEMORY:
            _merge(manifest, _MEMORY[(session, turn)])
        if _drop_records(directory, manifest, tokens):
            _save(directory, manifest)


def expire_redo(session: str) -> int:
    """A new operator message ends every redo offer in ``session``. Returns records expired.

    Records live on the newest turn of the undone range, so every turn a record names is
    flagged — a later redo of any of them, alone or together, answers ``redo_expired``.
    """
    count = 0
    with _LOCK:
        manifests: list[tuple[Path, dict]] = []
        for directory in _children(_root() / _safe(session)):
            try:
                manifests.append((directory, _read(directory)))
            except (OSError, ValueError):
                continue
        covered: set[str] = set()
        for directory, manifest in manifests:
            records = manifest.get("redo") or {}
            if not records:
                continue
            count += len(records)
            covered.add(manifest.get("turn"))
            for record in records.values():
                covered.update(mark[0] for mark in record.get("marks") or [] if mark)
            _drop_records(directory, manifest)
            manifest["redo_expired"] = True
            _save(directory, manifest)
        for directory, manifest in manifests:
            if manifest.get("turn") in covered and not manifest.get("redo_expired"):
                manifest["redo_expired"] = True
                _save(directory, manifest)
    return count


def redo_token(project: str, path: str) -> str:
    """The key of a file's redo record within a turn (shared by save_redo and the restore)."""
    return _safe(project + "\0" + path)
