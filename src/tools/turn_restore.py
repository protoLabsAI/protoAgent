"""Restore files from the per-turn undo journal (tools.turn_undo, ADR 0112 undo amendment).

``undo(session, turns, paths=None)`` puts the files the agent's own file tools changed in
``turns`` back to the bytes they had before the OLDEST of those turns. It follows the same
revision-check model as ``code_workspace.save_document``: it never writes over a state the
journal did not see.

* ``turns`` is a contiguous newest-first range ("undo to here") whose newest turn is the
  newest one that is not yet fully undone. Every turn newer than the range must be undone.
* Per path, the file on disk must match the newest recorded revision in the range, and each
  turn's first prior revision must equal the previous turn's last revision (a gap means some
  other writer edited it in between). A path an earlier undo already restored counts with its
  prior revision as its expected state.
* Any conflict changes nothing (all-or-nothing). With an explicit ``paths`` list only those
  paths are restored, and only when none of them conflict; the rest are ``not_restored``.
* The writer is unknown, so a conflict says the file "changed after the turn" (or "during the
  turn"); it never says who changed it.
* A write that fails part way rolls the already-restored files back to the bytes they had a
  moment before. If a rollback fails too, each file is reported as restored, rolled back or
  unknown by re-reading the disk. A partial restore is never reported as success.
* ``incomplete`` is true when a turn in the range had writers undo does not track (commands,
  delegates) or paths it could not record, so no caller can claim the whole turn was undone.
"""

from __future__ import annotations

import logging
import os
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from tools import turn_undo
from tools.code_workspace import hidden, pinned_directory, revision
from tools.fs_tools import _edit_lock, _write_text_verbatim

if TYPE_CHECKING:
    from tools.fs_tools import ProjectRegistry

log = logging.getLogger(__name__)
_ABSENT = turn_undo._ABSENT


@dataclass
class UndoResult:
    """What did and didn't happen. ``restored`` lists only files really put back."""

    restored: list[str] = field(default_factory=list)
    #: ``[{path, reason}]`` — files the turns changed that this undo left as they are.
    not_restored: list[dict] = field(default_factory=list)
    #: ``[{path, reason}]`` — why nothing (or not the requested files) was restored.
    conflicts: list[dict] = field(default_factory=list)
    incomplete: bool = False
    incomplete_reasons: list[str] = field(default_factory=list)
    #: Paths an earlier undo already restored; nothing was written for them.
    already_undone: list[str] = field(default_factory=list)
    #: After a failed write: files put back to the bytes they had before this undo started…
    rolled_back: list[str] = field(default_factory=list)
    #: …and files whose state could not be confirmed.
    unknown: list[str] = field(default_factory=list)
    error: str | None = None
    message: str = ""
    captured_during_command: list[str] = field(default_factory=list)
    #: ``[{path, reason}]`` — undone files whose replaced bytes could not be saved for redo.
    not_redoable: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.conflicts and self.error is None


@dataclass
class _Plan:
    key: tuple[str, str]
    display: str
    project: str
    rel: str
    #: (turn, turn-local manifest key) for mark_undone, oldest first.
    marks: list[tuple[str, str]]
    expected: str  # revision the disk must hold now
    target_revision: str  # revision after restore (prior of the oldest turn)
    prior: bytes | None  # bytes to restore, None = remove the file
    done: bool  # every entry already undone
    captured: bool
    path: Path | None = None
    saved: str | None = None  # text on disk before writing (None = absent)
    #: Redo only: the (record turn, token) pairs this redo consumes.
    records: list[tuple[str, str]] = field(default_factory=list)


class _Failure(Exception):
    pass


class RedoExpired(Exception):
    """Every redo record of the requested turns expired with a new message (409 redo_expired)."""


REDO_EXPIRED = "Redo is no longer offered: a new message was sent after the undo."


def _changed(path: str, when: str = "after", what: str = "the turn") -> dict:
    return {"path": path, "reason": f"{path} changed {when} {what}."}


def _range(session: str, turns: list[str]) -> list[dict]:
    """Validate "undo to here" and return the loaded turns, newest first."""
    if not turns or len(set(turns)) != len(turns):
        raise ValueError("Choose one or more distinct turns, newest first.")
    listed = [row["turn"] for row in turn_undo.list_turns(session)]
    if turns[0] not in listed:
        raise ValueError(f"Turn {turns[0]!r} is not in the undo journal (unknown or pruned).")
    start = listed.index(turns[0])
    if listed[start:start + len(turns)] != list(turns):
        raise ValueError("Turns must be a contiguous newest-first range from the undo journal.")
    try:
        loaded = [turn_undo.load_turn(session, turn) for turn in turns]
        newer = [turn_undo.load_turn(session, turn) for turn in listed[:start]]
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError("A turn in this range is no longer available to undo.") from exc
    for row in newer:
        if set(row["paths"]) - set(row["undone_paths"]):
            raise ValueError(f"Undo newer turn {row['turn']!r} first: undo runs newest first.")
    return loaded


def _key(row: dict, name: str) -> tuple[str, str]:
    """(project, relative path) for a turn-local manifest name."""
    entry = row["files"].get(name)
    if entry is not None:
        return entry["project"], entry["path"]
    if row["project"]:
        return row["project"], name
    project, _, rel = name.partition("/")  # mixed turn: quote(project)/rel
    return unquote(project), rel


def _plans(loaded: list[dict]) -> tuple[dict[str, _Plan], dict[str, str], list[dict], list[str]]:
    """Chain each path through the range: (plans, not-undoable reasons, conflicts, incomplete reasons)."""
    chains: dict[tuple[str, str], list[tuple[str, str, dict]]] = {}
    blocked: dict[tuple[str, str], str] = {}
    reasons: list[str] = []
    changed_during: set[tuple[str, str]] = set()
    for row in reversed(loaded):  # oldest first
        for warning in row["unrecorded"]:
            if warning.get("reason") and warning["reason"] not in reasons:
                reasons.append(warning["reason"])
        for item in row["not_undoable"]:
            blocked[_key(row, item["path"])] = item["reason"]
        for name, entry in row["files"].items():
            if entry.get("reason"):
                continue
            key = (entry["project"], entry["path"])
            chains.setdefault(key, []).append((row["turn"], name, entry))
            if name in row["changed_during_turn"]:
                changed_during.add(key)

    single = len({key[0] for key in [*chains, *blocked]}) <= 1

    def display(key: tuple[str, str]) -> str:
        return key[1] if single else quote(key[0], safe="") + "/" + key[1]

    plans: dict[str, _Plan] = {}
    conflicts: list[dict] = []
    for key, chain in chains.items():
        if key in blocked:
            continue  # a later unsupported write in the range: never restore over it
        shown = display(key)
        done = all(entry.get("undone") for _, _, entry in chain)
        effective = None
        gap = False
        for _, _, entry in chain:
            if effective is not None and entry["prior_revision"] != effective:
                gap = True
            effective = entry["prior_revision"] if entry.get("undone") else entry["last_revision"]
        if not done and key in changed_during:
            conflicts.append(_changed(shown, "during"))
        elif not done and gap:
            conflicts.append(_changed(shown))
        oldest = chain[0][2]
        plans[shown] = _Plan(
            key=key, display=shown, project=key[0], rel=key[1],
            captured=any(entry.get("captured_during_command") for _, _, entry in chain),
            marks=[(turn, name) for turn, name, _ in chain],
            expected=effective, target_revision=oldest["prior_revision"], prior=oldest["prior"], done=done,
        )
    not_undoable = {}
    for key, reason in blocked.items():
        shown = display(key)
        not_undoable[shown] = reason
        line = f"{shown} could not be undone: {reason}"
        if line not in reasons:
            reasons.append(line)
    return plans, not_undoable, conflicts, reasons


def _resolve(plan: _Plan, registry: ProjectRegistry) -> dict | None:
    """Fence, hidden and snapshot checks. Returns a conflict or None."""
    if hidden(plan.rel) or hidden(plan.display):
        return {"path": plan.display, "reason": f"{plan.display} cannot be restored: secret-like path or Git metadata."}
    try:
        target = registry.resolve(plan.project, plan.rel)
    except ValueError as exc:
        return {"path": plan.display, "reason": f"{plan.display} cannot be restored: {exc}"}
    project = registry.get(plan.project)
    if hidden(target.as_posix()) or hidden(target.relative_to(project.root).as_posix()):
        return {"path": plan.display, "reason": f"{plan.display} cannot be restored: secret-like path or Git metadata."}
    if not project.write:
        return {"path": plan.display, "reason": f"{plan.display} cannot be restored: project is read-only."}
    if plan.prior is not None:
        try:
            text = plan.prior.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None or revision(target, text) != plan.target_revision:
            return {"path": plan.display, "reason": f"{plan.display} cannot be restored: its saved copy is invalid."}
    elif plan.target_revision != _ABSENT:
        return {"path": plan.display, "reason": f"{plan.display} cannot be restored: its saved copy is missing."}
    plan.path = target
    return None


def _disk(target: Path) -> tuple[str | None, str | None]:
    """(revision or "absent" or None, text). Raises OSError when it can't be read safely."""
    return turn_undo._before(target)


def _put(target: Path, text: str | None, *, exclusive: bool = False) -> None:
    """Write ``text`` verbatim (or remove for None) under a pinned parent directory."""
    with pinned_directory(target.parent) as parent:
        leaf = target if parent is None else Path(target.name)
        if target.resolve() != target:
            raise OSError("Path changed during undo")
        if text is None:
            try:
                os.unlink(leaf, dir_fd=parent)
            except FileNotFoundError:
                pass
        elif exclusive:
            # A deleted file is recreated only where nothing exists now.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(leaf, flags, 0o666, dir_fd=parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
        else:
            _write_text_verbatim(leaf, text, dir_fd=parent)


def _write(plan: _Plan) -> None:
    if plan.prior is None:
        _put(plan.path, None)
    else:
        _put(plan.path, plan.prior.decode("utf-8"), exclusive=plan.saved is None)


def _rollback(touched: list[_Plan], result: UndoResult) -> None:
    for plan in reversed(touched):
        try:
            current = _disk(plan.path)[0]
            if current != (plan.expected):
                _put(plan.path, plan.saved, exclusive=plan.saved is not None and current == _ABSENT)
            result.rolled_back.append(plan.display)
            continue
        except Exception:
            log.warning("Undo rollback failed for %s", plan.display, exc_info=True)
        try:
            current = _disk(plan.path)[0]
        except Exception:
            current = None
        if current == plan.expected:
            result.rolled_back.append(plan.display)
        elif current == plan.target_revision:
            result.restored.append(plan.display)
        else:
            result.unknown.append(plan.display)


def _publish(plans: list[_Plan]) -> None:
    by_project: dict[str, list[str]] = {}
    for plan in plans:
        by_project.setdefault(plan.project, []).append(plan.rel)
    try:
        from graph.fs_changes import publish_fs_changed

        for project, rels in by_project.items():
            publish_fs_changed(project, rels, source="undo")
    except Exception:  # noqa: BLE001 — a live view must never cost the restore's report
        log.debug("Undo change announce failed", exc_info=True)


def _mark(session: str, plans: list[_Plan]) -> None:
    by_turn: dict[str, list[str]] = {}
    for plan in plans:
        for turn, local in plan.marks:
            by_turn.setdefault(turn, []).append(local)
    for turn, locals_ in by_turn.items():
        try:
            turn_undo.mark_undone(session, turn, locals_)
        except Exception:
            log.warning("Could not mark undone paths in turn journal", exc_info=True)


def undo(
    session: str, turns: list[str], paths: list[str] | None = None, *, registry: ProjectRegistry | None = None,
) -> UndoResult:
    """Undo ``turns`` (newest first) for ``paths`` (default: every path). See the module doc.

    Paths are named as in the result: project-relative, or ``<project>/<path>`` (project
    URL-quoted) when the range spans more than one project. ``registry`` defaults to the live
    fs fence. Raises ValueError for a range that isn't "undo to here" or is no longer journaled.
    """
    loaded = _range(session, list(turns))
    if registry is None:
        from tools.fs_tools import live_project_registry

        registry = live_project_registry()
    candidates, blocked, conflicts, reasons = _plans(loaded)
    result = UndoResult(incomplete=bool(reasons), incomplete_reasons=reasons)
    pending = _choose(candidates, blocked, paths, registry, result, conflicts,
                      unknown="was not changed by these turns", since="the turn")
    newest = loaded[0]["turn"]

    def prepare(plans: list[_Plan]) -> None:
        # Save the bytes this undo replaces as its redo record, before anything is written.
        items = [{
            "name": plan.display, "project": plan.project, "path": plan.rel, "wrote": plan.target_revision,
            "saved": plan.expected, "text": plan.saved, "marks": plan.marks,
        } for plan in plans]
        missed = turn_undo.save_redo(session, newest, items, registry)
        result.not_redoable = [{"path": name, "reason": reason} for name, reason in sorted(missed.items())]

    def finish(done: list[_Plan], plans: list[_Plan]) -> None:
        _mark(session, done)
        # A file this undo did not restore has nothing to redo.
        left = [_record_token(plan) for plan in plans if plan not in done]
        if left:
            try:
                turn_undo.drop_redo(session, newest, left)
            except Exception:
                log.warning("Could not drop redo records", exc_info=True)
        names = {plan.display for plan in done}
        result.not_redoable = [row for row in result.not_redoable if row["path"] in names]

    return _apply(session, pending, conflicts, result, prepare=prepare, finish=finish)


def _record_token(plan: _Plan) -> str:
    return turn_undo.redo_token(plan.project, plan.rel)


def _choose(
    candidates: dict[str, _Plan], blocked: dict[str, str], paths: list[str] | None, registry: ProjectRegistry,
    result: UndoResult, conflicts: list[dict], *, unknown: str, since: str,
) -> list[_Plan]:
    """Select ``paths`` (default all), report the rest, and collect every path's conflicts."""
    selected = set(candidates) if paths is None else set(paths)
    for name in sorted(selected - set(candidates) - set(blocked)):
        result.not_restored.append({"path": name, "reason": f"{name} {unknown}."})
    for name, reason in sorted(blocked.items()):
        result.not_restored.append({"path": name, "reason": f"{name} could not be undone: {reason}"})
    for name in sorted(set(candidates) - selected):
        result.not_restored.append({"path": name, "reason": f"{name} was not selected."})

    chosen = [candidates[name] for name in sorted(selected & set(candidates))]
    for plan in chosen:
        if plan.done:
            result.already_undone.append(plan.display)
    pending = [plan for plan in chosen if not plan.done]
    result.captured_during_command = [plan.display for plan in pending if plan.captured]
    for plan in pending:
        conflict = _resolve(plan, registry)
        if conflict:
            conflicts.append(conflict)
    # Read-only: say why an unselected path would not restore either (reported as not_restored).
    for name in sorted(set(candidates) - selected):
        plan = candidates[name]
        if plan.done:
            continue
        conflict = _resolve(plan, registry)
        if conflict is None:
            try:
                if _disk(plan.path)[0] != plan.expected:
                    conflict = _changed(plan.display, what=since)
            except OSError:
                conflict = {"path": plan.display, "reason": f"{plan.display} could not be read safely."}
        if conflict:
            conflicts.append(conflict)
    return pending


def read_only_projects(
    session: str, turns: list[str], paths: list[str] | None = None, *, registry: ProjectRegistry,
) -> list[str]:
    """Projects that ``undo(session, turns, paths)`` would write but are now read-only.

    Same range validation (ValueError, as ``undo``) and path selection as ``undo``, so a
    caller can refuse the whole request before anything is written. Writes nothing.
    """
    candidates, _, _, _ = _plans(_range(session, list(turns)))
    return _read_only(candidates, paths, registry)


def _read_only(candidates: dict[str, _Plan], paths: list[str] | None, registry: ProjectRegistry) -> list[str]:
    selected = set(candidates) if paths is None else set(paths)
    names: set[str] = set()
    for name in selected & set(candidates):
        plan = candidates[name]
        if plan.done:
            continue
        project = registry.get(plan.project)
        if project is not None and not project.write:
            names.add(plan.project)
    return sorted(names)


def _split(conflicts: list[dict], pending: list[_Plan], result: UndoResult) -> list[dict]:
    """Conflicts on chosen paths block; those on other paths are only not_restored."""
    names = {plan.display for plan in pending}
    mine = []
    for conflict in conflicts:
        if conflict["path"] in names:
            if conflict not in mine:
                mine.append(conflict)
        else:
            result.not_restored = [row for row in result.not_restored if row["path"] != conflict["path"]]
            result.not_restored.append(conflict)
    return mine


def _apply(
    session: str, pending: list[_Plan], conflicts: list[dict], result: UndoResult, *,
    since: str = "the turn", prepare=None, finish=None, nothing: str = "Nothing to undo.",
) -> UndoResult:
    """The one write path for undo and redo. ``prepare(pending)`` runs under the locks after
    the re-check, before any write; ``finish(done, pending)`` gets the files really restored."""
    result.conflicts = _split(conflicts, pending, result)
    unchanged = f"Nothing was restored: files changed {'after' if since == 'the undo' else 'since'} {since}."
    if result.conflicts:
        result.message = unchanged
        return result
    if not pending:
        result.message = "Already undone; nothing changed." if result.already_undone else nothing
        return result

    pending.sort(key=lambda plan: str(plan.path))
    with ExitStack() as stack:
        for target in sorted({str(plan.path) for plan in pending}):
            stack.enter_context(_edit_lock(Path(target)))
        # Re-check under the locks: the disk must still hold the newest recorded revision.
        for plan in pending:
            try:
                current, text = _disk(plan.path)
            except OSError:
                result.conflicts.append({"path": plan.display, "reason": f"{plan.display} could not be read safely."})
                continue
            if current != plan.expected:
                result.conflicts.append(_changed(plan.display, what=since))
                continue
            plan.saved = None if current == _ABSENT else text
        if result.conflicts:
            result.message = unchanged
            return result
        if prepare is not None:
            prepare(pending)

        touched: list[_Plan] = []
        for plan in pending:
            if plan.expected == plan.target_revision:
                continue  # already holds the prior bytes
            touched.append(plan)
            try:
                if hidden(plan.path.as_posix()):  # last-moment guard; _resolve checked too
                    raise _Failure("secret-like path")
                _write(plan)
            except Exception as exc:
                log.warning("Undo write failed for %s", plan.display, exc_info=True)
                result.error = f"Could not restore {plan.display}: {exc}"
                break
        if result.error is None:
            result.restored = [plan.display for plan in pending]
            result.message = f"Restored {len(result.restored)} file(s)."
            done = pending
        else:
            _rollback(touched, result)
            for plan in pending:
                if plan not in touched:
                    result.not_restored.append({"path": plan.display, "reason": f"{plan.display} was left as it was."})
            done = [plan for plan in touched if plan.display in result.restored]
            result.message = "Undo failed part way; see rolled_back and unknown."
    if finish is not None:
        finish(done, pending)
    elif done:
        _mark(session, done)
    _publish(touched)
    return result


# ── redo (the inverse of one or more undos, offered until the next message) ────────────


def _redo_plans(session: str, turns: list[str]) -> tuple[dict[str, _Plan], list[dict], list[str]]:
    """Chain each path's redo records, latest undo first: (plans, conflicts, unsaved paths).

    Raises ValueError for a range that isn't journaled, records undone together with turns
    outside ``turns``, or a later undo of the same file that must be redone first; and
    RedoExpired when the turns' records expired with a new message.
    """
    loaded = _range(session, turns)
    records, expired = turn_undo.load_redo(session)
    requested = set(turns)
    gathered = [record for record in records if {mark[0] for mark in record["marks"]} & requested]
    for record in gathered:
        outside = sorted({mark[0] for mark in record["marks"]} - requested)
        if outside:
            raise ValueError(f"Redo turn {outside[0]!r} too: those turns were undone together.")
    if not gathered and requested & expired:
        raise RedoExpired(REDO_EXPIRED)
    chains: dict[tuple[str, str], list[dict]] = {}
    for record in gathered:
        chains.setdefault((record["project"], record["path"]), []).append(record)
    for record in records:
        chain = chains.get((record["project"], record["path"]))
        if chain and record not in chain and record["seq"] > min(item["seq"] for item in chain):
            raise ValueError(f"Redo turn {record['marks'][0][0]!r} first: redo runs in reverse order of the undos.")

    # Manifest names are local to each turn. Match by file identity before naming
    # both saved and unsaved paths across the whole redo range.
    undone = {_key(row, name) for row in loaded for name in row["undone_paths"]}
    single = len({key[0] for key in undone | chains.keys()}) <= 1

    def display(key: tuple[str, str]) -> str:
        return key[1] if single else quote(key[0], safe="") + "/" + key[1]

    unsaved = sorted(display(key) for key in undone - chains.keys())
    plans: dict[str, _Plan] = {}
    conflicts: list[dict] = []
    for key, chain in chains.items():
        chain.sort(key=lambda item: item["seq"], reverse=True)  # latest undo first
        shown = display(key)
        if any(newer["saved"] != older["wrote"] for newer, older in zip(chain, chain[1:])):
            conflicts.append(_changed(shown, what="the undo"))
        oldest = chain[-1]
        marks: list[tuple[str, str]] = []
        for record in chain:
            marks.extend((turn, local) for turn, local in record["marks"] if (turn, local) not in marks)
        prior = oldest["data"]
        plans[shown] = _Plan(
            key=key, display=shown, project=key[0], rel=key[1], marks=marks, captured=False, done=False,
            expected=chain[0]["wrote"], target_revision=oldest["saved"],
            # A stored copy that can't be read is refused by _resolve as missing.
            prior=prior if oldest["stored"] else None,
            records=[(record["turn"], record["token"]) for record in chain],
        )
    return plans, conflicts, unsaved


def redo(
    session: str, turns: list[str], paths: list[str] | None = None, *, registry: ProjectRegistry | None = None,
) -> UndoResult:
    """Put back what an undo of ``turns`` replaced, if every file still holds what undo wrote.

    Same selection, locking, pinned writes, rollback and reporting as ``undo``; a file that
    changed after the undo is a conflict ("<path> changed after the undo") and nothing is
    written. Redone paths are no longer undone, so the turn can be undone again. Raises
    ValueError like ``undo`` and RedoExpired after a new message in the session.
    """
    turns = list(turns)
    candidates, conflicts, unsaved = _redo_plans(session, turns)
    if registry is None:
        from tools.fs_tools import live_project_registry

        registry = live_project_registry()
    result = UndoResult()
    pending = _choose(candidates, {}, paths, registry, result, conflicts,
                      unknown="has nothing to redo in these turns", since="the undo")
    # Undone files whose replaced bytes the undo could not save stay undone; say so.
    for name in unsaved:
        if paths is None or name in paths:
            result.not_restored = [item for item in result.not_restored if item["path"] != name]
            result.not_restored.append({"path": name, "reason": f"{name} can't be redone: the undo could not save its bytes."})

    def finish(done: list[_Plan], _plans: list[_Plan]) -> None:
        by_turn: dict[str, list[str]] = {}
        consumed: dict[str, list[str]] = {}
        for plan in done:
            for turn, local in plan.marks:
                by_turn.setdefault(turn, []).append(local)
            for turn, token in plan.records:
                consumed.setdefault(turn, []).append(token)
        for turn, locals_ in by_turn.items():
            try:
                turn_undo.mark_redone(session, turn, locals_)
            except Exception:
                log.warning("Could not clear undone paths in turn journal", exc_info=True)
        for turn, tokens in consumed.items():
            try:
                turn_undo.drop_redo(session, turn, tokens)
            except Exception:
                log.warning("Could not drop consumed redo records", exc_info=True)

    return _apply(session, pending, conflicts, result, since="the undo", finish=finish, nothing="Nothing to redo.")


def read_only_redo_projects(
    session: str, turns: list[str], paths: list[str] | None = None, *, registry: ProjectRegistry,
) -> list[str]:
    """``read_only_projects`` for ``redo``: same validation and selection; writes nothing."""
    candidates, _, _ = _redo_plans(session, list(turns))
    return _read_only(candidates, paths, registry)
