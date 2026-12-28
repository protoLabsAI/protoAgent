"""Server-side directory browser for the console's path fields.

Every path setting — Work folders (``filesystem.projects``, ADR 0007), the project
dir, the checkpoint/commons/secrets paths — was a free-text box, and typing is the
one input method that can't tell you the folder doesn't exist. A fat-fingered work
folder is skipped at graph build, and if it was the only one the ENTIRE fs toolset
unbinds; the operator sees tools vanish with no cause. A picker makes that
unrepresentable: you can only choose a directory that's really there.

**Why server-side and not the browser's own picker.** The console configures a
server that is often NOT the machine running the browser (tailnet, fleet members,
Docker). ``<input webkitdirectory>`` yields the CLIENT's files under a fake root, and
``showDirectoryPicker()`` yields an opaque handle with no path at all — both describe
the wrong machine, and neither can produce the absolute server path these settings
need. So the server lists its own filesystem and the client walks it. In the desktop
app the two machines coincide, which is why this one path works everywhere.

**Authority.** Listing necessarily reaches OUTSIDE the fs fence — you're choosing
what to fence. That grants nothing new: the same operator can already type any
absolute path into the same field, and every ``/api`` route is already
operator-authed. Kept narrow anyway — directory NAMES only, never file contents,
never a write.

**The code pane (ADR 0112)** lives here too — ``/api/fs/file``, ``/api/fs/diff`` and the
fallback poll's ``/api/fs/stamp`` (a fingerprint only, never content) —
but on the opposite side of that line: they return file CONTENT, so they never leave
the fs fence (``tools.fs_tools.live_project_registry``, the ``read_file`` chokepoint),
refuse secret-like names (``tools.fs_secrets``), and run git only through the hardened
argv in ``tools.git_read``. Editing requires write access and a current revision.
These routes are an opt-in toolset
(``filesystem.code_pane``, default off): off, the routes answer 404 ``{code: "disabled"}`` —
checked per request against the live config, so a settings save flips them without a
restart.

**Open in the host editor** — ``POST /api/fs/open-in-editor`` — runs the host's
``filesystem.editor_command`` on a fenced project file, through the same helper as the
agent's ``open_in_editor`` tool (``tools.fs_tools.open_in_host_editor``), refusing
secret-like names like the pane does. It is a side effect on the SERVER's screen, so it only
answers a console on the same machine (:func:`_same_machine`).
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import Request  # module-level so the stringized `request: Request` annotation resolves

log = logging.getLogger("protoagent.server")

_LOOPBACK_CLIENTS = frozenset({"localhost"})


def _same_machine(client_host: str | None, origin: str | None) -> bool:
    """Is this request from a console running on the server's own machine?

    ``POST /api/fs/open-in-editor`` pops a window on the HOST's screen; a console on another
    machine (LAN/tailnet browser, a fleet hub proxying a remote member, Docker's gateway) would
    open the editor where nobody is looking. So: the TCP peer must be loopback, AND a browser's
    ``Origin`` (which the fleet proxy forwards untouched) must be a loopback or desktop-webview
    origin — a LAN browser reaching a LOCAL member through a hub arrives over loopback, but
    with its LAN origin. No ``Origin`` = a non-browser caller already on loopback (a script)."""
    import ipaddress

    from a2a_impl.hosts import CONSOLE_ORIGIN_RE

    host = (client_host or "").strip()
    try:
        loopback = host in _LOOPBACK_CLIENTS or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        return False
    return origin is None or bool(CONSOLE_ORIGIN_RE.match(origin.strip().lower()))


# A directory listing is a UI convenience, not a data dump: cap it so a browse of
# /nix/store or a node_modules can't build a 100k-entry response.
_MAX_ENTRIES = 1000


def _safe_name(entry) -> str:
    try:
        return entry.name
    except Exception:  # noqa: BLE001 — a broken dirent must not kill the listing
        return ""


def _listing(target: Path, *, files: bool, hidden: bool) -> tuple[list[dict], bool]:
    """The visible entries plus whether the cap dropped any.

    Consumes ``iterdir()`` lazily rather than materializing it — a /nix/store-sized
    directory shouldn't cost a list of 100k Path objects to show 1000 rows. The cap is
    applied AFTER the sort on purpose: truncating mid-scan would show an arbitrary
    subset, where this shows the first N in the order the operator is looking at. That
    keeps a bounded worst case for the FILTERED set only, which is the right trade for
    a picker — and `truncated` tells the UI to say so rather than imply completeness.
    """
    out: list[dict] = []
    try:
        entries = target.iterdir()
    except PermissionError as exc:
        raise PermissionError(f"permission denied: {target}") from exc
    for entry in entries:
        name = _safe_name(entry)
        if not name or (not hidden and name.startswith(".")):
            continue
        try:
            # follow_symlinks default: a symlinked dir is browsable as a dir, which is
            # what the operator sees in Finder. Containment is enforced when the chosen
            # path is SAVED (fs_tools re-resolves), not here.
            is_dir = entry.is_dir()
        except OSError:  # dangling symlink / unreadable mount — skip, don't fail
            continue
        if not is_dir and not files:
            continue
        out.append({"name": name, "path": str(entry), "kind": "dir" if is_dir else "file"})
    # Directories first, then case-insensitive by name — Finder/Explorer ordering, so
    # the list reads the way the operator expects it to.
    out.sort(key=lambda e: (e["kind"] != "dir", e["name"].casefold()))
    return out[:_MAX_ENTRIES], len(out) > _MAX_ENTRIES


def register_browse_routes(app) -> None:
    from fastapi import HTTPException
    from fastapi.responses import PlainTextResponse

    @app.get("/api/fs/browse")
    async def _api_fs_browse(path: str = "", files: bool = False, hidden: bool = False):
        """List directories under ``path`` so the console can offer a folder picker.

        Blank ``path`` starts at the operator's home. ``files=true`` also lists files
        (for the file-valued settings like ``checkpoint.db_path``); ``hidden=true``
        includes dot-entries. Read-only: names + kinds, never contents.
        """
        import asyncio

        try:
            # EVERY filesystem call goes in one worker — resolve/exists/is_dir block just
            # as hard as the listing does on a cold or network mount, so leaving those
            # three on the event loop would stall the whole server for the same reason
            # the listing would.
            return await asyncio.to_thread(_browse, path, files=files, hidden=hidden)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except NotADirectoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except OSError as exc:  # pragma: no cover — resolve rarely raises on posix
            raise HTTPException(status_code=400, detail=f"can't read {path}: {exc}") from exc

    @app.get("/api/fs/roots")
    async def _api_fs_roots():
        """``{roots: {project name: absolute root}}`` — the live fs fence.

        The fs tools speak in PROJECT-RELATIVE paths (``read_file(project, path)``),
        so the console needs each project's absolute root to turn a tool call's path
        into an "open in editor" link. Computed by ``tools.fs_tools.project_roots``,
        the same projection the tools resolve against — NOT ``/api/projects``, whose
        ADR 0095 registry can be shadowed by explicit ``filesystem.projects`` or the
        workspace default. Read-only; empty when the filesystem primitive is off.
        """
        import asyncio

        from runtime.state import STATE
        from tools.fs_tools import project_roots

        cfg = getattr(STATE, "graph_config", None)
        if cfg is None:
            return {"roots": {}}
        # is_dir() per root — off the event loop, like every other fs call here.
        return {"roots": await asyncio.to_thread(project_roots, cfg)}

    # ── code pane (ADR 0112) ─────────────────────────────────────────────────────
    # Unlike /api/fs/browse these return file CONTENT, so they stay INSIDE the fs fence:
    # every path goes through the same `live_project_registry(cfg).resolve` chokepoint
    # read_file uses, and a secret-like name (tools/fs_secrets.py) is refused even for
    # the operator — the pane is a display surface (screen shares, screenshots), not an
    # exfiltration-proof boundary, so it errs on the side of not painting keys.

    def _fs_error(status: int, code: str, reason: str):
        return HTTPException(status_code=status, detail={"code": code, "reason": reason})

    def _require_code_pane() -> None:
        """404 ``disabled`` unless the code pane toolset is on — read LIVE per request, so
        the routes follow a hot-reloaded ``filesystem.code_pane`` with no restart."""
        from runtime.state import STATE
        from tools.fs_tools import code_pane_enabled

        if not code_pane_enabled(getattr(STATE, "graph_config", None)):
            raise _fs_error(404, "disabled", "the code pane is off (filesystem.code_pane)")

    def _require_filesystem() -> None:
        """404 ``disabled`` unless the filesystem toolset is on (``filesystem.enabled``) — the
        per-turn undo list/undo/redo routes need only the tools that journal the writes, not
        the code pane (#6070). Read LIVE per request, like ``_require_code_pane``."""
        from runtime.state import STATE

        cfg = getattr(STATE, "graph_config", None)
        if cfg is None or not getattr(cfg, "filesystem_enabled", False):
            raise _fs_error(404, "disabled", "the filesystem tools are off (filesystem.enabled)")

    def _resolve(project: str, path: str):
        """(registry project, resolved target) or raise ValueError — the fs-tool fence."""
        from runtime.state import STATE
        from tools.fs_tools import live_project_registry

        registry = live_project_registry(getattr(STATE, "graph_config", None))
        target = registry.resolve(project, path)
        return registry.get(project), target

    def _fence(project: str, path: str):
        proj, target = _resolve(project, path)
        return proj.root, target

    def _concealed(path: str, resolved: Path) -> bool:
        from tools.fs_secrets import is_concealed_path

        if is_concealed_path(path) or is_concealed_path(resolved):
            log.info("Code pane refused a secret-like path")
            return True
        return False

    def _read_file(project: str, path: str, start: int, end: int | None) -> dict | PlainTextResponse:
        import os

        from tools.fs_secrets import is_secret_path
        from tools.code_workspace import hidden, pinned_directory, revision
        from tools.fs_view import NotARegularFile, guess_language, open_regular, read_window, sniff_binary

        try:
            proj, target = _resolve(project, path)
            root = proj.root
        except ValueError as exc:
            raise _fs_error(400, "bad_path", str(exc)) from exc
        # Denied BEFORE any existence check — a 403-vs-404 split would be an oracle for
        # which secret files exist. Checked on the requested name AND on the resolved
        # target, so `notes.txt -> .env` is refused too.
        if _concealed(path, target.relative_to(root)):
            return PlainTextResponse("Not found\n", status_code=404)
        reason = is_secret_path(path) or is_secret_path(target.relative_to(root))
        if reason:
            raise _fs_error(403, "denied", f"secret-like file: {reason}")
        if not target.exists():
            raise _fs_error(404, "not_found", f"no such file: {path}")
        if target.is_dir():
            raise _fs_error(400, "not_a_file", f"not a file: {path}")
        # Everything below reads ONE descriptor that open_regular has verified is a regular
        # file — a FIFO would block the worker forever, and a path swapped for a symlink
        # after `_fence` resolved it must not be followed.
        try:
            with pinned_directory(target.parent) as parent:
                fh = open_regular(target if parent is None else Path(target.name), dir_fd=parent)
        except NotARegularFile as exc:
            raise _fs_error(400, "not_a_file", f"not a file: {path}") from exc
        except FileNotFoundError as exc:
            raise _fs_error(404, "not_found", f"no such file: {path}") from exc
        rel = target.relative_to(root).as_posix()
        with fh:
            base = {
                "project": project,
                "path": rel,
                "size": os.fstat(fh.fileno()).st_size,
                "language": guess_language(rel),
            }
            if sniff_binary(fh):
                return {
                    **base,
                    "line_count": None,
                    "start": None,
                    "end": None,
                    "truncated": False,
                    "binary": True,
                    "text": None,
                }
            try:
                win = read_window(fh, start, end)
            except ValueError as exc:
                raise _fs_error(400, "bad_range", str(exc)) from exc
        if proj.write and start == 1 and end is None and not win.truncated:
            if not hidden(rel) and (token := revision(target, win.text)):
                base["revision"] = token
        return {
            **base,
            "line_count": win.line_count,
            "start": win.start,
            "end": win.end,
            "truncated": win.truncated,
            "binary": False,
            "text": win.text,
        }

    @app.get("/api/fs/file")
    async def _api_fs_file(project: str, path: str, start: str = "1", end: str | None = None):
        """Lines ``start..end`` of a fenced project file for the console code pane.

        Same fence as ``read_file``; concealed names return 404, other secrets 403 ``denied``. A binary file
        answers with metadata and ``text: null``. Capped per response (2 MB of text,
        20,000 lines, 2,000 chars per line) with ``truncated`` set — page with
        ``start=end+1``. Read-only.
        """
        import asyncio

        _require_code_pane()
        # Parsed by hand, not as `int` params: FastAPI's own 422 has a different shape from
        # every other error this route returns ({code, reason}), and the console keys on code.
        try:
            start_n = int(start.strip()) if start and start.strip() else 1
            end_n = int(end.strip()) if end is not None and end.strip() else None
        except ValueError as exc:
            raise _fs_error(400, "bad_range", f"start/end must be integers (got start={start!r}, end={end!r})") from exc
        try:
            return await asyncio.to_thread(_read_file, project, path, start_n, end_n)
        except HTTPException:
            raise
        except OSError as exc:
            raise _fs_error(400, "unreadable", f"can't read {path}: {exc}") from exc

    def _workspace(project: str, path: str, query: str = "", body: dict | None = None):
        from graph.fs_changes import publish_fs_changed
        from tools.code_workspace import WorkspaceError, explore, hidden, save_document

        try:
            if not path.strip() or ".." in Path(path).parts:
                raise ValueError("Choose a project-relative path.")
            proj, target = _resolve(project, path)
            if _concealed(path, target.relative_to(proj.root)):
                return PlainTextResponse("Not found\n", status_code=404)
            rel = target.relative_to(proj.root).as_posix()
            if hidden(path) or hidden(rel):
                raise _fs_error(403, "denied", "This path is hidden.")
            if body is None:
                return {**explore(proj.root, target, query), "write": proj.write}
            if not proj.write:
                raise _fs_error(403, "read_only", "This project is read-only.")
            base = body.get("revision")
            text = body.get("text")
            creating = body.get("create") is True
            if not isinstance(text, str) or (base is not None if creating else not isinstance(base, str)):
                raise _fs_error(400, "bad_request", "Provide text and a base revision or request file creation.")
            if rel != path:
                raise ValueError("Use the canonical project path.")
            token = save_document(proj.root, target, text, base)
            publish_fs_changed(project, [rel], source="operator")
            return {"path": rel, "revision": token}
        except WorkspaceError as exc:
            raise _fs_error(exc.status, exc.code, str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise _fs_error(400, "bad_path", str(exc)) from exc
        except OSError as exc:
            raise _fs_error(400, "io_error", exc.strerror or "File operation failed.") from exc

    @app.get("/api/fs/explore")
    async def _api_fs_explore(project: str, path: str = ".", query: str = ""):
        """List a fenced folder or search for a literal in paths and code."""
        import asyncio

        _require_code_pane()
        return await asyncio.to_thread(_workspace, project, path, query.strip())

    @app.post("/api/fs/file")
    async def _api_fs_save(request: Request):
        """Save against a GET revision, or exclusively create an empty file."""
        import asyncio

        _require_code_pane()
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise _fs_error(400, "bad_request", "Expected a JSON object.")
        try:
            body = await request.json()
        except ValueError as exc:
            raise _fs_error(400, "bad_request", "Invalid JSON.") from exc
        if not isinstance(body, dict):
            raise _fs_error(400, "bad_request", "Expected a JSON object.")
        project, path = body.get("project"), body.get("path")
        if not isinstance(project, str) or not isinstance(path, str):
            raise _fs_error(400, "bad_request", "Project and path are required.")
        return await asyncio.to_thread(_workspace, project, path, body=body)

    def _diff(project: str) -> dict:
        from tools.git_read import working_tree_diff

        try:
            root, _ = _fence(project, ".")
        except ValueError as exc:
            raise _fs_error(400, "bad_path", str(exc)) from exc
        d = working_tree_diff(root)
        if not d.is_git:
            return {"project": project, "is_git": False, "files": [], "patch": ""}
        return {
            "project": project,
            "is_git": True,
            "head": d.head,
            "branch": d.branch,
            "files": [f.as_dict() for f in d.files],
            "patch": d.patch,
            "truncated": d.truncated,
        }

    @app.get("/api/fs/diff")
    async def _api_fs_diff(project: str):
        """The project's working tree vs ``HEAD`` (tracked changes + untracked files).

        Hardened git (tools/git_read.py): no external diff, textconv, filter, fsmonitor or
        hook can run, whatever the repository's config/attributes say. Secret-like paths
        are listed ``denied: true`` with their content omitted. Patch capped at 1 MB.
        """
        import asyncio

        from tools.git_read import GitError, GitTimeout

        _require_code_pane()

        try:
            return await asyncio.to_thread(_diff, project)
        except HTTPException:
            raise
        except GitTimeout as exc:
            raise _fs_error(504, "timeout", "git took longer than 10s") from exc
        except GitError as exc:
            raise _fs_error(400, "git_error", str(exc)) from exc
        except OSError as exc:
            raise _fs_error(400, "unreadable", f"can't read {project}: {exc}") from exc

    def _stamp(project: str, path: str) -> dict:
        import hashlib
        import os
        import time

        from tools.git_read import STAMP_SLOW_MS

        from tools.fs_secrets import is_secret_path
        from tools.git_read import working_tree_stamp

        try:
            root, _ = _fence(project, ".")
        except ValueError as exc:
            raise _fs_error(400, "bad_path", str(exc)) from exc
        started = time.monotonic()
        tree = working_tree_stamp(root)
        parts = [tree or "not-git"]
        if path:
            # The open file too: in a non-git project (or past a clean→clean rewrite git
            # can't see) its own size + mtime is the only change signal. Metadata only —
            # and not even that for a secret-like name the pane refuses to show.
            try:
                _, target = _fence(project, path)
                if is_secret_path(path) or is_secret_path(target.relative_to(root)):
                    parts.append("denied")
                else:
                    st = os.stat(target)
                    parts.append(f"{st.st_size}:{st.st_mtime_ns}")
            except (ValueError, OSError):
                parts.append("-")
        stamp = hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # `slow` tells the console's poll to back off (exponentially, up to ~30 s): a huge
        # repo's stamp must not cost a core per open pane.
        out = {
            "project": project,
            "is_git": tree is not None,
            "stamp": stamp,
            "elapsed_ms": elapsed_ms,
            "slow": elapsed_ms > STAMP_SLOW_MS,
        }
        if path:
            # That file's own fingerprint, apart from the rest of the tree: a Preview pick's
            # exact line goes stale only when ITS file moves, not when any file does.
            out["file"] = hashlib.sha256(parts[1].encode()).hexdigest()[:24]
        return out

    @app.get("/api/fs/stamp")
    async def _api_fs_stamp(project: str, path: str = ""):
        """A cheap fingerprint of the project's working tree (and, with ``path``, of that
        one file) for the code pane's fallback poll: the console asks every ~2 s while the
        pane is on screen and refetches ``/api/fs/diff`` / ``/api/fs/file`` only when the
        stamp moves — catching edits no tool reported (a terminal, an editor). Hardened git
        plumbing that never hashes content, plus ``lstat``s; ``slow: true`` past
        ``STAMP_SLOW_MS`` makes the console back off (ADR 0112)."""
        import asyncio

        from tools.git_read import GitError, GitTimeout

        _require_code_pane()
        try:
            return await asyncio.to_thread(_stamp, project, path)
        except HTTPException:
            raise
        except GitTimeout as exc:
            raise _fs_error(504, "timeout", "git took too long") from exc
        except GitError as exc:
            raise _fs_error(400, "git_error", str(exc)) from exc
        except OSError as exc:
            raise _fs_error(400, "unreadable", f"can't read {project}: {exc}") from exc

    # ── per-turn undo of agent edits (ADR 0112 #turn-undo) ──────────────────────────
    # Journal listing (tools.turn_undo) and restore (tools.turn_restore). Metadata only on
    # the way out — the journal's prior bytes never leave the server.
    _TURN_FIELDS = (
        "turn", "task", "at", "project", "paths", "not_undoable", "changed_during_turn",
        "captured_during_command", "unrecorded", "undone_paths", "redoable", "preview",
    )

    _TURN_RUNNING = "Engineer is still working in this session. Undo when the turn ends."

    def _refuse_if_turn_running(session: str) -> None:
        """409 ``turn_running`` while a turn runs on ``session`` — the same per-session busy
        signal the console's session state reports (``runtime.turn_activity``). A running
        turn may still be writing the files (and the journal) an undo would restore."""
        from runtime import turn_activity

        if turn_activity.is_active(session):
            raise HTTPException(status_code=409, detail={
                "code": "turn_running", "error": _TURN_RUNNING, "reason": _TURN_RUNNING,
            })

    def _undo_list(session: str) -> dict:
        from tools.turn_undo import list_turns

        return {
            "session": session,
            "turns": [{name: row.get(name) for name in _TURN_FIELDS} for row in list_turns(session)],
        }

    def _restore_apply(session: str, turns: list[str], paths: list[str] | None, *, redo: bool) -> dict:
        from runtime.state import STATE
        from tools import turn_restore
        from tools.fs_tools import live_project_registry
        from tools.turn_undo import list_turns

        if redo:
            check_read_only, restore = turn_restore.read_only_redo_projects, turn_restore.redo
        else:
            check_read_only, restore = turn_restore.read_only_projects, turn_restore.undo

        listed = {row["turn"] for row in list_turns(session)}
        for turn in turns:
            if turn not in listed:
                raise _fs_error(404, "unknown_turn", f"Turn {turn!r} is not in the undo journal (unknown or pruned).")
        registry = live_project_registry(getattr(STATE, "graph_config", None))
        try:
            # Validate the range and check write access for exactly the selected files.
            read_only = check_read_only(session, turns, paths, registry=registry)
            if read_only:
                raise _fs_error(403, "read_only", f"Project {read_only[0]!r} is read-only; nothing was restored.")
            # A turn may have started while we checked the journal.
            _refuse_if_turn_running(session)
            result = restore(session, turns, paths, registry=registry)
        except turn_restore.RedoExpired as exc:
            raise HTTPException(status_code=409, detail={
                "code": "redo_expired", "error": str(exc), "reason": str(exc),
            }) from exc
        except ValueError as exc:
            # Missing, pruned or corrupt snapshots are 404. Invalid ranges are 400.
            if exc.__cause__ is not None or "not in the undo journal" in str(exc):
                raise _fs_error(404, "unknown_turn", str(exc)) from exc
            raise _fs_error(400, "bad_range", str(exc)) from exc

        if result.conflicts:
            raise HTTPException(status_code=409, detail={
                "code": "conflict", "reason": result.message, "conflicts": result.conflicts,
            })
        body = {
            "restored": result.restored, "not_restored": result.not_restored, "message": result.message,
            # Redo can be incomplete too (file permissions it could not restore).
            "incomplete": result.incomplete, "incomplete_reasons": result.incomplete_reasons,
        }
        if not redo:
            body.update(
                captured_during_command=result.captured_during_command,
                already_undone=result.already_undone,
                not_redoable=result.not_redoable,
            )
        if result.error is not None:
            # Part-way failure: the exact per-file state, never a success.
            raise HTTPException(status_code=500, detail={
                "code": "partial_failure", "reason": result.error, **body,
                "rolled_back": result.rolled_back, "unknown": result.unknown,
            })
        return body

    async def _undo_body(request: Request) -> tuple[str, list[str], list[str] | None]:
        """The shared ``{session, turns, paths?}`` body of undo and redo (400 when malformed)."""
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise _fs_error(400, "bad_request", "Expected a JSON object.")
        try:
            body = await request.json()
        except ValueError as exc:
            raise _fs_error(400, "bad_request", "Invalid JSON.") from exc
        if not isinstance(body, dict):
            raise _fs_error(400, "bad_request", "Expected a JSON object.")
        session, turns, paths = body.get("session"), body.get("turns"), body.get("paths")
        if not isinstance(session, str) or not session.strip():
            raise _fs_error(400, "bad_request", "session is required.")
        if not isinstance(turns, list) or not turns or not all(isinstance(t, str) and t for t in turns):
            raise _fs_error(400, "bad_request", "turns must be a non-empty list of turn ids, newest first.")
        if paths is not None and (
            not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths)
        ):
            raise _fs_error(400, "bad_request", "paths must be a non-empty list of paths.")
        if len(set(turns)) != len(turns):
            raise _fs_error(400, "bad_range", "Choose distinct turns, newest first.")
        return session, turns, paths

    @app.get("/api/fs/undo")
    async def _api_fs_undo_list(session: str = ""):
        """The session's undo journal, newest turn first: which paths each agent turn
        changed, which it couldn't record, and what is already undone. Never file content."""
        import asyncio

        _require_filesystem()
        if not session.strip():
            raise _fs_error(400, "bad_request", "session is required.")
        return await asyncio.to_thread(_undo_list, session)

    async def _restore_request(request: Request, *, redo: bool) -> dict:
        import asyncio

        _require_filesystem()
        session, turns, paths = await _undo_body(request)
        _refuse_if_turn_running(session)
        try:
            return await asyncio.to_thread(_restore_apply, session, turns, paths, redo=redo)
        except HTTPException:
            raise
        except OSError as exc:
            action = "Redo" if redo else "Undo"
            raise _fs_error(500, "io_error", exc.strerror or f"{action} could not read the journal.") from exc

    @app.post("/api/fs/undo")
    async def _api_fs_undo(request: Request):
        """Undo agent turns: ``{session, turns: [newest first, contiguous], paths?}``.

        All-or-nothing by default; ``paths`` restores only those files. 409 ``turn_running``
        while a turn runs in the session (nothing written; GET stays allowed), 409 ``conflicts``
        when a file changed after the turn (nothing written), 403 ``read_only``, 404
        ``unknown_turn``, 400 for a malformed body or a range that isn't "undo to here",
        500 ``partial_failure`` with the per-file state after a failed write."""
        return await _restore_request(request, redo=False)

    @app.post("/api/fs/undo/redo")
    async def _api_fs_undo_redo(request: Request):
        """Redo undone turns: ``{session, turns, paths?}`` puts back the bytes the undo replaced.

        Offered until the next message in the session (409 ``redo_expired`` after it). Same
        guards and shapes as undo: 409 ``turn_running``, 409 ``conflicts`` ("<path> changed
        after the undo", nothing written), 403 ``read_only``, 404 ``unknown_turn``, 400 for a
        malformed body or turns undone together with others, 500 ``partial_failure``."""
        return await _restore_request(request, redo=True)

    @app.get("/api/fs/undo/preview")
    async def _api_fs_undo_preview(session: str = "", turn: str = ""):
        """The turn's Preview before/after pair (``tools.turn_undo.preview_for_turn``) for the
        chat's turn result: ``{before, after}`` JPEG data URLs, ``after`` null until captured.
        Read-only. A turn with no pair (no Preview, pruned, undone, unknown) is normal, not an
        error: 200 ``{before: null, after: null}``. The list's ``preview`` flag says when to ask."""
        import asyncio

        _require_code_pane()
        if not session.strip() or not turn.strip():
            raise _fs_error(400, "bad_request", "session and turn are required.")

        def run() -> dict:
            from runtime.state import STATE
            from tools.fs_tools import live_project_registry
            from tools.turn_undo import list_turns, preview_for_turn

            row = next((r for r in list_turns(session) if r["turn"] == turn), None)
            if row is None or not row.get("project"):
                raise FileNotFoundError(turn)
            registry = live_project_registry(getattr(STATE, "graph_config", None), create=False)
            pair = preview_for_turn((session, turn), row["project"], registry)

            def url(b64):
                return f"data:image/jpeg;base64,{b64}" if isinstance(b64, str) and b64 else None

            return {"before": url(pair.get("before")), "after": url(pair.get("after"))}

        try:
            return await asyncio.to_thread(run)
        except (OSError, ValueError, KeyError):
            return {"before": None, "after": None}

    # ── variations of one turn (tools.turn_variants) — alternate file sets in the journal ──
    async def _variant_body(request: Request, *, variant: bool) -> dict:
        """``{session, turn, variant?|label?}`` (400 when malformed)."""
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise _fs_error(400, "bad_request", "Expected a JSON object.")
        try:
            body = await request.json()
        except ValueError as exc:
            raise _fs_error(400, "bad_request", "Invalid JSON.") from exc
        if not isinstance(body, dict):
            raise _fs_error(400, "bad_request", "Expected a JSON object.")
        for name in ("session", "turn", *(("variant",) if variant else ())):
            if not isinstance(body.get(name), str) or not body[name].strip():
                raise _fs_error(400, "bad_request", f"{name} is required.")
        if not isinstance(body.get("label", ""), str):
            raise _fs_error(400, "bad_request", "label must be a string.")
        return body

    def _variant_call(fn, *args, **kwargs):
        from runtime.state import STATE
        from tools import turn_variants
        from tools.fs_tools import live_project_registry

        registry = live_project_registry(getattr(STATE, "graph_config", None))
        try:
            return fn(*args, registry=registry, **kwargs)
        except turn_variants.UnknownVariant as exc:
            raise _fs_error(404, exc.code, str(exc)) from exc
        except turn_variants.VariantConflict as exc:
            if exc.unsavable:
                reason = "Nothing was saved: some files of the turn can't be saved."
            else:
                reason = f"Nothing was saved: files changed {'during' if exc.during_turn else 'after'} the turn."
            raise HTTPException(status_code=409, detail={
                "code": "conflict", "reason": reason,
                "conflicts": exc.conflicts,
            }) from exc
        except turn_variants.VariantError as exc:
            raise _fs_error(400, "bad_variant", str(exc)) from exc

    def _variant_result(result) -> dict:
        read_only = [row for row in result.conflicts if "read-only" in row["reason"]]
        if read_only:
            raise _fs_error(403, "read_only", read_only[0]["reason"])
        if result.conflicts:
            raise HTTPException(status_code=409, detail={
                "code": "conflict", "reason": result.message, "conflicts": result.conflicts,
            })
        body = {"variant": result.variant, "written": result.written, "not_included": result.not_included,
                "message": result.message}
        if result.error is not None:
            raise HTTPException(status_code=500, detail={
                "code": "partial_failure", "reason": result.error, **body,
                "rolled_back": result.rolled_back, "unknown": result.unknown,
            })
        return body

    async def _variant_request(request: Request, action: str) -> dict:
        import asyncio

        from tools import turn_variants

        _require_code_pane()
        body = await _variant_body(request, variant=action != "save")
        session, turn = body["session"], body["turn"]
        _refuse_if_turn_running(session)

        def run() -> dict:
            # A turn may have started while we read the request — re-check for every action.
            _refuse_if_turn_running(session)
            if action == "save":
                return _variant_call(turn_variants.save_variant, session, turn, label=body.get("label", ""))
            fn = turn_variants.switch_variant if action == "switch" else turn_variants.keep_variant
            return _variant_result(_variant_call(fn, session, turn, body["variant"]))

        try:
            return await asyncio.to_thread(run)
        except HTTPException:
            raise
        except OSError as exc:
            raise _fs_error(500, "io_error", exc.strerror or "Could not read the undo journal.") from exc

    @app.get("/api/fs/undo/variants")
    async def _api_fs_undo_variants(session: str = "", turn: str = ""):
        """List Original and up to four variations with optional untrusted Preview JPEG data URLs."""
        import asyncio

        from tools import turn_variants

        _require_code_pane()
        if not session.strip() or not turn.strip():
            raise _fs_error(400, "bad_request", "session and turn are required.")

        def run() -> dict:
            try:
                return turn_variants.list_variants(session, turn)
            except turn_variants.UnknownVariant as exc:
                raise _fs_error(404, "unknown_turn", str(exc)) from exc
            except turn_variants.VariantError as exc:
                raise _fs_error(400, "bad_variant", str(exc)) from exc

        return await asyncio.to_thread(run)

    @app.post("/api/fs/undo/variants")
    async def _api_fs_undo_variants_save(request: Request):
        """Save the turn's files as they are now as a variation: ``{session, turn, label?}``.

        At most four per turn (400 ``bad_variant``). 409 ``conflict`` when a file changed after
        the turn (nothing saved), 409 ``turn_running``, 404 ``unknown_turn``. Secret-like paths
        and Git metadata are never stored (``not_included`` in the GET)."""
        return await _variant_request(request, "save")

    @app.post("/api/fs/undo/variants/switch")
    async def _api_fs_undo_variants_switch(request: Request):
        """Write a saved variation or the pre-turn state (``original``): ``{session, turn, variant}``.

        Same rules as undo: all-or-nothing, 409 ``conflict`` when a file no longer holds the
        journal's last expected state (an operator save; nothing written), 403 ``read_only``,
        404 ``unknown_turn``/``unknown_variant``, 500 ``partial_failure`` after a failed write."""
        return await _variant_request(request, "switch")

    @app.post("/api/fs/undo/variants/keep")
    async def _api_fs_undo_variants_keep(request: Request):
        """Make a variation the turn's result and discard the others: ``{session, turn, variant}``.

        Original cannot be kept (400 ``bad_variant``). Uses the same checks as switching.
        Undo of the turn still restores the pre-turn files."""
        return await _variant_request(request, "keep")

    # ── open in the host editor ──────────────────────────────────────────────────
    # EditorOpenError code → HTTP status. Codes are the console's contract ({code, reason}).
    _EDITOR_STATUS = {
        "bad_path": 400,
        "denied": 403,
        "not_found": 404,
        "not_a_file": 400,
        "bad_line": 400,
        "bad_command": 400,
        "launch_failed": 502,
    }

    def _open_in_editor(project: str, path: str, line: int | None) -> str:
        from runtime.state import STATE
        from tools.fs_tools import EditorOpenError, host_editor_name, live_project_registry, open_in_host_editor

        cfg = getattr(STATE, "graph_config", None)
        editor = host_editor_name(cfg)
        if not editor:
            raise _fs_error(404, "disabled", "no host editor is configured (filesystem.editor_command)")
        command = str(getattr(cfg, "filesystem_editor_command", "") or "").strip()
        try:
            open_in_host_editor(live_project_registry(cfg), command, project, path, line, deny_secrets=True)
        except EditorOpenError as exc:
            raise _fs_error(_EDITOR_STATUS.get(exc.code, 400), exc.code, str(exc)) from exc
        return editor

    @app.post("/api/fs/open-in-editor")
    async def _api_fs_open_in_editor(request: Request, body: dict | None = None):
        """Open ``{project, path, line?}`` in the HOST's ``filesystem.editor_command`` → ``{ok, editor}``.

        The console's "Open in editor" fallback when its own editor link (Settings ▸ Chat ▸
        Open files in) has none. Same fence, argv and detached launch as the agent's
        ``open_in_editor`` tool; secret-like names are 403 ``denied`` (checked before
        existence, like ``/api/fs/file``). 404 ``disabled`` with no editor command; 403
        ``not_local`` unless the console is on this machine; 502 ``launch_failed`` when the
        editor CLI is missing or exits non-zero. ``/api/runtime/status``
        ``editor_command_configured`` says whether to try."""
        import asyncio

        b = body if isinstance(body, dict) else {}
        if not _same_machine(request.client.host if request.client else None, request.headers.get("origin")):
            raise _fs_error(403, "not_local", "the host editor only opens for a console on the same machine")
        project, path, line = b.get("project"), b.get("path"), b.get("line")
        if not isinstance(project, str) or not project.strip() or not isinstance(path, str) or not path.strip():
            raise _fs_error(400, "bad_request", "project and path are required strings")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            raise _fs_error(400, "bad_line", "line must be a positive integer")
        editor = await asyncio.to_thread(_open_in_editor, project, path, line)
        return {"ok": True, "editor": editor}

    def _browse(path: str, *, files: bool, hidden: bool) -> dict:
        """Resolve + validate + list, entirely inside the worker thread. Raises the
        stdlib OSError subclasses; the handler maps them to status codes."""
        raw = (path or "").strip()
        target = (Path(raw).expanduser() if raw else Path.home()).resolve()
        if not target.exists():
            raise FileNotFoundError(f"no such folder: {target}")
        if not target.is_dir():
            raise NotADirectoryError(f"not a folder: {target}")
        entries, truncated = _listing(target, files=files, hidden=hidden)
        parent = str(target.parent) if target.parent != target else None
        return {
            "path": str(target),
            "parent": parent,
            "entries": entries,
            "truncated": truncated,
            "roots": _roots(),
        }

    def _roots() -> list[dict]:
        """Jump-off points for the picker, so a first open isn't a walk up from wherever.

        Home, the box root (where instance data lives), and any already-configured work
        folders — the places an operator actually points this thing. Non-existent
        entries are dropped so the picker never offers a dead link.
        """
        from runtime.state import STATE

        candidates: list[tuple[str, str]] = [("Home", str(Path.home()))]
        try:
            from infra.paths import instance_paths, workspace_dir

            candidates.append(("Workspace", str(workspace_dir())))
            candidates.append(("protoAgent", str(instance_paths().box_root)))
        except Exception:  # noqa: BLE001 — roots are a convenience, never a hard failure
            pass
        cfg = getattr(STATE, "graph_config", None)
        for proj in (getattr(cfg, "filesystem_projects", None) or []) if cfg else []:
            if isinstance(proj, dict) and str(proj.get("path") or "").strip():
                candidates.append((str(proj.get("name") or proj["path"]), str(proj["path"])))
        out: list[dict] = []
        seen: set[str] = set()
        for label, raw in candidates:
            try:
                resolved = Path(raw).expanduser().resolve()
                if not resolved.is_dir():
                    continue
            except OSError:
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            out.append({"label": label, "path": key})
        return out
