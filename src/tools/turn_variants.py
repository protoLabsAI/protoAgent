"""Variations of one agent turn: alternate file sets held in the per-turn undo journal.

Built on :mod:`tools.turn_undo` (ADR 0112, "Variations are real code versions, built on the
per-turn undo journal"). A turn's journal already knows, per file, the bytes from before the
turn (``prior``) and the revision the turn last left on disk (``last_revision``/``last_mode``).
A variation is a saved copy of that last state for every undoable file of the turn:

* ``save_variant`` stores the files the turn changed, exactly as they are on disk now, as one
  variation (at most :data:`MAX_VARIANTS`) and makes it the active one.
* ``switch_variant`` writes another variation into the working tree. Original is a built-in
  choice backed by the journal's prior snapshots while a set exists. A file the variation
  doesn't name (the turn first touched it after the variation was saved) goes back to its
  pre-turn bytes, which is what it held when that variation was saved.
* ``keep_variant`` makes one variation the turn's result and discards the stored others.

Switching follows undo's rules (:mod:`tools.turn_restore`): every file must still hold the
journal's last expected revision and mode, and also the active variation (so unsaved agent
edits are never thrown away); any conflict writes nothing; a write that fails part way rolls
the written files back; secret-like paths and Git metadata are never stored or written. After a
switch the journal's ``last_revision``/``last_mode`` follow the new variation, so undo of the
turn still restores the pre-turn state and redo/conflict checks stay exact.

Variation bytes live beside the turn's manifest (``variant-<id>-<token>``), so the journal's
turn-count and byte limits prune them with the turn. ``list_variants`` returns metadata and
optional untrusted Preview pictures, never the stored source files.
"""

from __future__ import annotations

import base64
import logging
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from infra.paths import atomic_write
from tools import turn_undo
from tools.code_workspace import hidden, revision
from tools.fs_tools import _edit_lock
from tools.fs_view import MAX_RESPONSE_BYTES, open_regular
from tools.turn_restore import _RestoreDirs, _put as _restore_put, _read_conflict
from tools.turn_undo import modes_differ

if TYPE_CHECKING:
    from tools.fs_tools import ProjectRegistry

log = logging.getLogger(__name__)

MAX_VARIANTS = 4
_ORIGINAL = "original"
_ABSENT = turn_undo._ABSENT
_MAX_LABEL = 200
SECRET = "secret-like path or Git metadata"


class VariantError(ValueError):
    """The request can't apply to this turn (400): too many variations, undone turn, …"""


class UnknownVariant(LookupError):
    """The turn or variation is not in the journal (404). ``code`` names which one."""

    def __init__(self, message: str, *, code: str = "unknown_turn"):
        super().__init__(message)
        self.code = code


class VariantConflict(Exception):
    """Files changed after the journal's last expected state; nothing was stored or written."""

    def __init__(self, conflicts: list[dict], *, during_turn: bool = False, unsavable: bool = False):
        super().__init__("; ".join(row["reason"] for row in conflicts))
        self.conflicts = conflicts
        self.during_turn = during_turn
        #: True when files can't be stored at all (fence, secret path, missing project) rather
        #: than having changed after the turn.
        self.unsavable = unsavable


@dataclass
class VariantResult:
    """What a switch did. ``written`` lists only files really changed on disk."""

    variant: str = ""
    written: list[str] = field(default_factory=list)
    #: ``[{path, reason}]`` — why nothing was written.
    conflicts: list[dict] = field(default_factory=list)
    #: ``[{path, reason}]`` — files of the turn a variation never covers (not undoable).
    not_included: list[dict] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    error: str | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return not self.conflicts and self.error is None


@dataclass
class _Step:
    token: str
    display: str
    project: str
    rel: str
    expected: str
    target: str  # revision to write ("absent" = remove)
    target_mode: int | None
    text: str | None  # bytes to write, None = remove
    dirs: _RestoreDirs
    path: Path | None = None
    saved: str | None = None
    saved_mode: int | None = None


def _blob(directory: Path, variant: str, token: str) -> Path:
    for part in (variant, token):
        if not part or len(part) > 64 or part.strip("0123456789abcdef"):
            raise OSError("Invalid variation record")
    return directory / f"variant-{variant}-{token}"


def _registry(registry: ProjectRegistry | None) -> ProjectRegistry:
    if registry is not None:
        return registry
    from tools.fs_tools import live_project_registry

    return live_project_registry()


def _load(session: str, turn: str) -> tuple[Path, dict]:
    """Caller holds turn_undo._LOCK. A turn with an in-memory failure marker can't vary."""
    try:
        directory, manifest = turn_undo._load(session, turn)
    except (OSError, ValueError) as exc:
        raise UnknownVariant(f"Turn {turn!r} is not in the undo journal (unknown or pruned).") from exc
    if directory is None or (session, turn) in turn_undo._MEMORY:
        raise VariantError("Undo could not record every change of this turn, so it has no variations.")
    return directory, manifest


def _save_manifest(directory: Path, manifest: dict) -> None:
    try:
        turn_undo._save(directory, manifest)
    except OSError:
        # _save prunes AFTER atomic replacement. A pruning failure must not
        # roll files back (or discard new copies) under an already committed manifest.
        if turn_undo._read(directory) != manifest:
            raise
        log.warning("Journal saved but cleanup failed", exc_info=True)


def _entries(manifest: dict) -> tuple[dict[str, dict], list[dict]]:
    """(token → undoable entry, [{path, reason}] for files a variation never covers)."""
    project, names = turn_undo._paths(manifest)
    shown = {id(entry): name for name, entry in names.items()}
    usable: dict[str, dict] = {}
    excluded: list[dict] = []
    for token, entry in manifest["files"].items():
        name = shown.get(id(entry), entry["path"])
        if hidden(entry["path"]) or hidden(name):
            excluded.append({"path": name, "reason": f"{name}: {SECRET}."})
        elif entry.get("reason") or "prior_revision" not in entry or "last_revision" not in entry:
            excluded.append({"path": name, "reason": f"{name}: {entry.get('reason') or 'not recorded by undo.'}"})
        else:
            usable[token] = {**entry, "display": name}
    return usable, sorted(excluded, key=lambda row: row["path"])


def _state(manifest: dict) -> dict:
    return manifest.get("variants") or {"items": [], "active": None}


def _find(state: dict, variant: str | None) -> dict:
    if variant == _ORIGINAL and state["items"]:
        # Missing files already fall back to their pre-turn snapshots.
        return {"id": _ORIGINAL, "files": {}}
    for item in state["items"]:
        if item["id"] == variant:
            return item
    raise UnknownVariant(f"Variation {variant!r} is not stored for this turn.", code="unknown_variant")


def _refuse_undone(entries: dict[str, dict]) -> None:
    if any(entry.get("undone") for entry in entries.values()):
        raise VariantError("This turn is undone; redo it before using its variations.")


def _changed_during(entries: dict[str, dict]) -> list[dict]:
    """Undo can't separate an intervening edit from the agent's next write."""
    return [
        {"path": entry["display"], "reason": f"{entry['display']} changed during the turn."}
        for entry in entries.values() if entry.get("changed")
    ]


def _public(item: dict, active: str | None) -> dict:
    return {
        "id": item["id"], "label": item.get("label", ""), "at": item["at"], "active": item["id"] == active,
        "paths": sorted(record["display"] for record in item["files"].values()),
    }


def _picture_path(directory: Path, variant: str) -> Path:
    return directory / f"variant-{turn_undo._safe(variant)}.jpeg.b64"


def _valid_picture(image: str | None) -> bool:
    if not isinstance(image, str) or not 0 < len(image) <= turn_undo._MAX_PREVIEW_CHARS:
        return False
    try:
        data = base64.b64decode(image, validate=True)
    except ValueError:
        return False
    return data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")


def _picture(directory: Path, variant: str) -> str | None:
    try:
        with open_regular(_picture_path(directory, variant)) as stream:
            image = stream.read(turn_undo._MAX_PREVIEW_CHARS + 1).decode("ascii")
        if _valid_picture(image):
            return image
    except (OSError, ValueError):
        pass  # Missing, pruned or corrupt pictures don't prevent flipping the files.
    return None


def list_variants(session: str, turn: str, *, pictures: bool = True) -> dict:
    """The turn's variations, oldest first. Original uses the turn's before shot."""
    with turn_undo._LOCK:
        directory, manifest = _load(session, turn)
        state = _state(manifest)
        entries, excluded = _entries(manifest)
        active = state.get("active")
        rows = [_public(item, active) for item in state["items"]]
        if rows:
            rows.insert(0, {
                "id": _ORIGINAL, "label": "Original", "at": manifest["at"], "active": active == _ORIGINAL,
                "paths": sorted(entry["display"] for entry in entries.values()),
            })
    # Images are immutable and optional. Don't hold the journal lock to decode
    # up to four large JPEGs; a concurrent keep or prune just leaves a gap.
    if pictures:
        for row in rows[1:]:
            if image := _picture(directory, row["id"]):
                row["screenshot"] = f"data:image/jpeg;base64,{image}"
    return {
        "turn": turn, "active": active, "max": MAX_VARIANTS, "variants": rows,
        "not_included": excluded,
    }


def _read(target: Path) -> tuple[str | None, str | None, int | None]:
    return turn_undo._before(target)


def _resolve(registry: ProjectRegistry, project: str, rel: str, display: str) -> tuple[Path | None, dict | None]:
    """Fence and secret checks for one file. Returns (path, conflict)."""
    if hidden(rel) or hidden(display):
        return None, {"path": display, "reason": f"{display} cannot be written: {SECRET}."}
    try:
        target = registry.resolve(project, rel)
    except (OSError, RuntimeError, ValueError) as exc:
        return None, {"path": display, "reason": f"{display} cannot be written: {exc}"}
    root = registry.get(project).root
    if hidden(target.as_posix()) or hidden(target.relative_to(root).as_posix()):
        return None, {"path": display, "reason": f"{display} cannot be written: {SECRET}."}
    if target != root / rel:
        return None, {"path": display, "reason": f"{display} cannot be restored through a symlink."}
    return target, None


def save_variant(
    session: str, turn: str, *, label: str = "", registry: ProjectRegistry | None = None, agent: bool = False,
) -> dict:
    """Store the turn's files as they are on disk now as a new, active variation.

    Every undoable file must still hold the journal's last recorded revision and mode;
    otherwise this raises :class:`VariantConflict` and stores nothing. Secret-like paths and
    Git metadata are left out (``not_included``). Returns the ``list_variants`` row of the
    new variation.
    """
    registry = _registry(registry)
    label = (label or "").strip()[:_MAX_LABEL]
    with turn_undo._LOCK:
        _, manifest = _load(session, turn)
        entries, _ = _entries(manifest)
    if not entries:
        raise VariantError("This turn changed no files a variation can hold.")
    _refuse_undone(entries)
    targets: dict[str, Path] = {}
    conflicts: list[dict] = []
    for token, entry in entries.items():
        path, conflict = _resolve(registry, entry["project"], entry["path"], entry["display"])
        if conflict:
            conflicts.append(conflict)
        elif agent and not registry.get(entry["project"]).write:
            raise VariantError(f"{entry['display']} cannot be saved: project is read-only.")
        else:
            targets[token] = path
    if conflicts:
        raise VariantConflict(conflicts, unsavable=True)

    with ExitStack() as stack:
        for target in sorted({str(path) for path in targets.values()}):
            stack.enter_context(_edit_lock(Path(target)))
        with turn_undo._LOCK:
            directory, manifest = _load(session, turn)
            entries, _ = _entries(manifest)
            _refuse_undone(entries)
            if conflicts := _changed_during(entries):
                raise VariantConflict(conflicts, during_turn=True)
            state = _state(manifest)
            previous = state.get("active")
            if len(state["items"]) >= MAX_VARIANTS:
                raise VariantError(f"A turn holds at most {MAX_VARIANTS} variations.")
            if set(entries) - set(targets):
                raise VariantError("The turn changed while saving the variation; try again.")
            files: dict[str, dict] = {}
            texts: dict[str, str] = {}
            for token, entry in entries.items():
                try:
                    current, text, mode = _read(targets[token])
                except OSError:
                    conflicts.append(_read_conflict(registry.get(entry["project"]).root, targets[token], entry["display"]))
                    continue
                if current != entry["last_revision"] or modes_differ(mode, entry.get("last_mode")):
                    conflicts.append({"path": entry["display"], "reason": f"{entry['display']} changed after the turn."})
                    continue
                files[token] = {
                    "project": entry["project"], "path": entry["path"], "display": entry["display"],
                    "revision": current, "mode": mode,
                }
                if current != _ABSENT:
                    texts[token] = text
            if conflicts:
                raise VariantConflict(conflicts)
            variant = uuid4().hex
            reserve = sum(len(text.encode("utf-8")) for text in texts.values())
            if reserve > turn_undo._prune(directory.parent.parent, reserve=reserve) or not directory.exists():
                raise VariantError("Undo journal size limit reached, so the variation can't be saved.")
            written: list[Path] = []
            try:
                for token, text in texts.items():
                    blob = _blob(directory, variant, token)
                    atomic_write(blob, text, mode=0o600)
                    written.append(blob)
                item = {"id": variant, "label": label, "at": time.time(), "files": files}
                state["items"].append(item)
                state["active"] = variant
                manifest["variants"] = state
                _save_manifest(directory, manifest)
                if not directory.exists():
                    raise OSError("Undo journal size limit reached.")
            except Exception:
                for blob in written:
                    blob.unlink(missing_ok=True)
                raise

    # Commit the files first and release both locks before waiting for the browser.
    try:
        _capture_picture((session, turn), registry, manifest, previous)
    except Exception:
        log.debug("Variation Preview unavailable")
    return _public(item, variant)


def _capture_picture(key: tuple[str, str], registry: ProjectRegistry, saved: dict, previous: str | None) -> None:
    from graph.plugin_services import get_service

    capture = get_service("agent_browser.preview_variant")
    project, _ = turn_undo._paths(saved)
    baseline = saved.get("previews", {}).get(project)
    if not capture or not project or not baseline:
        return
    edit = turn_undo.preview_for_turn(key, project, registry)
    if edit["written"] != baseline["written"] or edit["binding"] != baseline["binding"]:
        return
    directory = turn_undo._directory(*key, registry)
    # A slow rebuild may still show the preceding variation. Watch for a change
    # from that frame, without touching the turn's actual before/after pair.
    if previous and previous != _ORIGINAL and (prior := _picture(directory, previous)):
        edit.update(page_before=prior, crop_before=prior)
    image = capture(project, registry.get(project).root, edit)
    if not _valid_picture(image):
        return
    with turn_undo._LOCK:
        directory, current = _load(*key)
        # A later edit, switch, keep or prune invalidates this late response.
        if current != saved:
            return
        if turn_undo._prune(directory.parent.parent, reserve=len(image)) < len(image) or not directory.exists():
            return
        atomic_write(_picture_path(directory, saved["variants"]["active"]), image, mode=0o600)


def _variant_text(directory: Path, variant: str, token: str, record: dict, at: Path) -> str | None:
    """The stored bytes of one file, checked against the revision the variation recorded."""
    if record["revision"] == _ABSENT:
        return None
    with open_regular(_blob(directory, variant, token)) as stream:
        data = stream.read(MAX_RESPONSE_BYTES + 1)
    text = data.decode("utf-8")
    if len(data) > MAX_RESPONSE_BYTES or revision(at, text) != record["revision"]:
        raise OSError("Invalid variation copy")
    return text


def _prior_text(directory: Path, token: str, entry: dict, at: Path) -> str | None:
    if entry["prior_revision"] == _ABSENT:
        return None
    snapshot = turn_undo._blob(directory, entry["blob"]) if "blob" in entry else directory / token
    with open_regular(snapshot) as stream:
        data = stream.read(MAX_RESPONSE_BYTES + 1)
    text = data.decode("utf-8")
    if len(data) > MAX_RESPONSE_BYTES or revision(at, text) != entry["prior_revision"]:
        raise OSError("Invalid undo snapshot")
    return text


def _wanted(state: dict, item: dict, token: str, entry: dict) -> tuple[str, int | None]:
    """(revision, mode) ``item`` holds for a file: its copy, else the pre-turn state."""
    record = item["files"].get(token)
    if record is not None:
        return record["revision"], record.get("mode")
    return entry["prior_revision"], entry.get("prior_mode")


def switch_variant(session: str, turn: str, variant: str, *, registry: ProjectRegistry | None = None) -> VariantResult:
    """Write ``variant`` into the working tree, all-or-nothing. See the module doc.

    Raises :class:`UnknownVariant` (404) and :class:`VariantError` (400). A file that
    changed since the journal's last expected state — an operator save, another writer, or
    an agent edit not saved as a variation — is a conflict and nothing is written.
    """
    return _apply(session, turn, variant, registry=registry, keep=False)


def keep_variant(
    session: str, turn: str, variant: str, *, registry: ProjectRegistry | None = None, agent: bool = False,
) -> VariantResult:
    """Make ``variant`` the turn's result: switch to it if needed, then drop every stored copy.

    Undo of the turn still restores the pre-turn state (the journal's prior bytes are
    untouched). A conflicting switch keeps every variation and writes nothing.
    """
    if variant == _ORIGINAL:
        raise VariantError("Original is the pre-turn state and cannot be kept.")
    return _apply(session, turn, variant, registry=registry, keep=True, agent=agent)


def _apply(
    session: str, turn: str, variant: str, *, registry: ProjectRegistry | None, keep: bool, agent: bool = False,
) -> VariantResult:
    """Validate, write and commit under the same locks, even when keeping the active variation."""
    registry = _registry(registry)
    result = VariantResult(variant=variant)
    with turn_undo._LOCK:
        _, manifest = _load(session, turn)
        entries, result.not_included = _entries(manifest)
        _find(_state(manifest), variant)
    _refuse_undone(entries)
    paths: dict[str, Path] = {}
    for token, entry in entries.items():
        path, conflict = _resolve(registry, entry["project"], entry["path"], entry["display"])
        if conflict:
            result.conflicts.append(conflict)
        else:
            paths[token] = path
            if not registry.get(entry["project"]).write:
                result.conflicts.append({"path": entry["display"],
                                         "reason": f"{entry['display']} cannot be written: project is read-only."})
    if result.conflicts:
        result.message = "Nothing was changed."
        return result

    touched: list[_Step] = []
    with ExitStack() as stack:
        for target in sorted({str(path) for path in paths.values()}):
            stack.enter_context(_edit_lock(Path(target)))
        with turn_undo._LOCK:
            directory, manifest = _load(session, turn)
            entries, result.not_included = _entries(manifest)
            _refuse_undone(entries)
            result.conflicts = _changed_during(entries)
            if result.conflicts:
                result.message = "Nothing was changed. Files changed during the turn."
                return result
            state = _state(manifest)
            item = _find(state, variant)
            active = _find(state, state.get("active"))
            if set(entries) - set(paths):
                raise VariantError("The turn changed while switching; try again.")
            steps: list[_Step] = []
            for token, entry in sorted(entries.items(), key=lambda pair: pair[1]["display"]):
                shown, at = entry["display"], paths[token]
                held = _wanted(state, active, token, entry)
                if held[0] != entry["last_revision"] or modes_differ(held[1], entry.get("last_mode")):
                    result.conflicts.append({"path": shown, "reason": f"{shown} changed since the variation was saved."})
                    continue
                try:
                    current, text, mode = _read(at)
                except OSError:
                    result.conflicts.append(_read_conflict(registry.get(entry["project"]).root, at, shown))
                    continue
                if current != entry["last_revision"] or modes_differ(mode, entry.get("last_mode")):
                    result.conflicts.append({"path": shown, "reason": f"{shown} changed after the turn."})
                    continue
                target, target_mode = _wanted(state, item, token, entry)
                if agent and current != _ABSENT and target == _ABSENT and registry.get(entry["project"]).no_delete:
                    result.conflicts.append({"path": shown, "reason": f"{shown}: project forbids deletes."})
                    continue
                try:
                    if token in item["files"]:
                        wanted = _variant_text(directory, variant, token, item["files"][token], at)
                    else:
                        wanted = _prior_text(directory, token, entry, at)
                except (OSError, ValueError):
                    result.conflicts.append({"path": shown, "reason": f"{shown}: its saved copy is invalid or missing."})
                    continue
                steps.append(_Step(
                    token=token, display=shown, project=entry["project"], rel=entry["path"], expected=current,
                    target=target, target_mode=target_mode, text=wanted, path=at,
                    dirs=_RestoreDirs(registry.get(entry["project"]).root),
                    saved=None if current == _ABSENT else text, saved_mode=mode,
                ))
            if result.conflicts:
                result.message = "Nothing was changed: files changed after the turn."
                return result

            for step in steps:
                if step.expected == step.target and not modes_differ(step.saved_mode, step.target_mode):
                    continue
                touched.append(step)
                try:
                    if hidden(step.path.as_posix()):  # last-moment guard; _resolve checked too
                        raise OSError("secret-like path")
                    _put(step)
                except Exception as exc:
                    log.warning("Variation write failed for %s", step.display, exc_info=True)
                    result.error = f"Could not write {step.display}: {exc}"
                    break
            if result.error is None:
                for step in steps:
                    entry = manifest["files"][step.token]
                    entry["last_revision"] = step.target
                    entry["last_mode"] = None if step.target == _ABSENT else _mode_after(step)
                if keep:
                    manifest.pop("variants")
                else:
                    state["active"] = variant
                try:
                    _save_manifest(directory, manifest)
                except Exception as exc:
                    log.warning("Variation journal save failed", exc_info=True)
                    result.error = f"Could not save the undo journal: {exc}"

            if result.error is not None:
                _rollback(touched, result)
                result.message = "Switching failed part way; see rolled_back and unknown."
            else:
                result.written = [step.display for step in touched]
                result.message = f"Switched to the variation ({len(result.written)} file(s) changed)."
                if keep:
                    _discard(directory, state)
                    result.message = (f"{result.message} " if result.written else "") + "Kept the variation; the others were discarded."
    _publish(touched)
    return result


def _mode_after(step: _Step) -> int | None:
    """The mode on disk after writing (a recreated file without a known mode gets the default)."""
    if step.target_mode is not None:
        return step.target_mode
    try:
        return turn_undo._before(step.path)[2]
    except OSError:
        return None


def _put(step: _Step) -> None:
    if step.text is None:
        _restore_put(step.path, None, None)
    else:
        _restore_put(step.path, step.text, step.target_mode, exclusive=step.saved is None,
            mode_only=step.expected == step.target, dirs=step.dirs)


def _rollback(touched: list[_Step], result: VariantResult) -> None:
    for step in reversed(touched):
        try:
            current, _, mode = _read(step.path)
            if (current, mode) != (step.expected, step.saved_mode):
                _restore_put(step.path, step.saved, step.saved_mode,
                    exclusive=step.saved is not None and current == _ABSENT, mode_only=current == step.expected,
                    dirs=step.dirs)
                current, _, mode = _read(step.path)
        except Exception:
            log.warning("Variation rollback failed for %s", step.display, exc_info=True)
            try:
                current, _, mode = _read(step.path)
            except Exception:
                current = mode = None
        if (current, mode) == (step.expected, step.saved_mode):
            result.rolled_back.append(step.display)
        else:
            result.unknown.append(step.display)
    _RestoreDirs.rollback(step.dirs for step in touched)


def _publish(steps: list[_Step]) -> None:
    by_project: dict[str, list[str]] = {}
    for step in steps:
        by_project.setdefault(step.project, []).append(step.rel)
    try:
        from graph.fs_changes import publish_fs_changed

        for project, rels in by_project.items():
            publish_fs_changed(project, rels, source="undo")
    except Exception:  # noqa: BLE001 — a live view must never cost the switch's report
        log.debug("Variation change announce failed", exc_info=True)


def _discard(directory: Path, state: dict) -> None:
    """Only remove copies once the saved manifest no longer references them."""
    for item in state["items"]:
        try:
            _picture_path(directory, item["id"]).unlink(missing_ok=True)
        except OSError:
            log.warning("Could not remove a variation picture", exc_info=True)
        for token in item["files"]:
            try:
                _blob(directory, item["id"], token).unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove a variation copy", exc_info=True)
