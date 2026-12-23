"""Engineer self-check on the shared Preview target, scoped to one undo turn."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import browser_stream, pick, preflight, runner, runtime

log = logging.getLogger("protoagent.plugins.agent_browser")
_CHECK_TIMEOUT = 15.0
_BEFORE_TIMEOUT = 5.0
_MARGIN = 24
_ASLEEP = "Error: Preview screenshots are timing out; the display may be asleep."
_PAINT = """(async () => {
    if (document.readyState !== 'complete') return false;
    await document.fonts.ready;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return true;
})()"""
# The turn-end capture must not disturb the operator's page (form input, an open
# dialog, React state). Let the dev server deliver the change itself (a hot update
# or its own full reload), then wait for the DOM to stay quiet and paint. A page
# that never quiets (an animation, a clock) is shot at the cap: it is what shows.
_SETTLE_QUIET_MS = 500
_SETTLE_CAP_MS = 3000
_SETTLE = """(async () => {
    if (document.readyState !== 'complete') {
        await new Promise(resolve => addEventListener('load', resolve, {once: true}));
    }
    await document.fonts.ready;
    await new Promise(resolve => {
        let quiet;
        const done = () => { observer.disconnect(); clearTimeout(quiet); clearTimeout(cap); resolve(); };
        const observer = new MutationObserver(() => { clearTimeout(quiet); quiet = setTimeout(done, %d); });
        observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
        quiet = setTimeout(done, %d);
        const cap = setTimeout(done, %d);
    });
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return true;
})()"""
# A settled shot that still equals the before may only mean the rebuild hasn't
# landed yet (a slow transform, a big bundle). Keep watching, still without a
# reload: a DOM change or a new document means settle and shoot again, and a
# fresh shot about every poll catches CSS-only updates (a swapped constructed
# stylesheet) the observer can't see. Only at the cap is "unchanged" the answer.
_AFTER_WAIT = 8.0
_AFTER_POLL = 0.5
_WATCH = """new Promise(resolve => {
    const observer = new MutationObserver(() => { observer.disconnect(); clearTimeout(poll); resolve(true); });
    observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
    const poll = setTimeout(() => { observer.disconnect(); resolve(false); }, %d);
})"""


def _check_view(server, tree: dict) -> None:
    """Check browser-reported frames, including file paths in SPA routes and query values."""
    from tools.code_workspace import hidden

    frame = tree["frame"]
    url = urlsplit(frame["url"])
    origin = urlsplit(server.url)
    if frame.get("unreachableUrl") or (url.scheme, url.netloc) != (origin.scheme, origin.netloc):
        raise ValueError("Not a project Preview")
    root = Path(server.root)
    for raw in (url.path, url.query, url.fragment, frame.get("urlFragment", "")):
        if len(raw) > 4096:
            raise ValueError("Unverifiable route")
        decoded = unquote(raw, errors="strict")
        if unquote(decoded) != decoded:
            raise ValueError("Ambiguous path")
        for value in re.split(r"[?&#=;]", decoded):
            path = value.replace("\\", "/").strip().lstrip("/")
            if not path:
                continue
            # Vite's /@fs/ is an absolute filesystem route, outside the
            # project-relative mapping. Never accept it as a Preview page.
            target = (root / path).resolve()
            if (path.startswith("@fs/") or not target.is_relative_to(root)
                    or hidden(target.as_posix()) or any(hidden(p) for p in path.split("/"))):
                raise ValueError("Protected file view")
    for child in tree.get("childFrames", []):
        _check_view(server, child)


async def _frame(cdp, manager, server):
    tree = (await cdp.call("Page.getFrameTree"))["frameTree"]
    await asyncio.to_thread(_check_view, server, tree)
    if manager.server is not server or not server.running():
        raise ValueError("Preview ended")
    frame = tree["frame"]
    return frame["loaderId"], (frame["url"], frame.get("urlFragment", ""))


async def _settle(cdp, manager, server, loader, view):
    """Wait, without reloading, for the page to take the change and go quiet.

    A dev server's own full reload replaces the document (a new loader for the
    same view) and destroys the evaluation context; follow it to the new document.
    """
    script = _SETTLE % (_SETTLE_QUIET_MS, _SETTLE_QUIET_MS, _SETTLE_CAP_MS)
    while True:
        try:
            settled = (await cdp.call("Runtime.evaluate", expression=script, awaitPromise=True,
                                      returnByValue=True))["result"].get("value")
        except browser_stream.CDPTimeout:
            raise
        except RuntimeError:
            settled = False  # Context destroyed by the dev server's reload.
        current_loader, current = await _frame(cdp, manager, server)
        if current != view:
            raise ValueError("Preview navigated")
        if settled and current_loader == loader:
            return loader
        loader = current_loader
        await asyncio.sleep(0.05)


async def _watch(cdp, manager, server, loader, view, seconds):
    """Wait up to ``seconds`` for a DOM change or a new document. True when one came."""
    try:
        changed = (await cdp.call("Runtime.evaluate", expression=_WATCH % max(1, int(seconds * 1000)),
                                  awaitPromise=True, returnByValue=True))["result"].get("value")
    except browser_stream.CDPTimeout:
        raise
    except RuntimeError:
        changed = True  # Context destroyed by the dev server's reload.
    current_loader, current = await _frame(cdp, manager, server)
    if current != view:
        raise ValueError("Preview navigated")
    return bool(changed) or current_loader != loader


async def _clip(cdp, manager, target):
    # Use the badge's live handle (path + tag only after a document change).
    # CDP clips use page coordinates, even for a scrolled Preview. Never move
    # the viewport to bring a picked element back on screen.
    located = await pick.Picker(cdp, manager).locate([target], include_offscreen=True)
    rect = located["rects"].get(target["key"])
    if (not isinstance(rect, list) or len(rect) != 4
            or not all(type(v) in (int, float) and math.isfinite(v) for v in rect)):
        return None
    metrics = await cdp.call("Page.getLayoutMetrics")
    view, page = metrics["cssLayoutViewport"], metrics["cssContentSize"]
    if "rect" in target:
        # The container must still exist, but the drag already has page coordinates.
        if rect[0] >= rect[2] or rect[1] >= rect[3]:
            return None
        left, top, right, bottom = target["rect"]
    else:
        left, top, right, bottom = rect
        left, right = left + view["pageX"], right + view["pageX"]
        top, bottom = top + view["pageY"], bottom + view["pageY"]
    if not (left < right and top < bottom and left < page["width"] and top < page["height"]
            and right > 0 and bottom > 0):
        return None
    x, y = max(0, math.floor(left) - _MARGIN), max(0, math.floor(top) - _MARGIN)
    width = min(page["width"], math.ceil(right) + _MARGIN) - x
    height = min(page["height"], math.ceil(bottom) + _MARGIN) - y
    return {"x": x, "y": y, "width": width, "height": height, "scale": min(1, 1024 / max(width, height))}


async def _snapshot(cfg, manager, server, edit=None, *, reload=True, nonce=None):
    """Attach without starting another screencast or changing the panel's viewport.

    ``reload=False`` (automatic turn-end and variation captures) never reloads or navigates
    the operator's tab; it waits for the page to settle on its own. With the
    turn's baseline, a shot equal to it is retaken until the page changes or
    ``_AFTER_WAIT`` passes.
    """
    session = runtime.shared_session_name()
    guard, owner = runner.guard(session), object()
    while not guard.try_acquire(owner):
        await asyncio.sleep(0.05)
    try:
        binary = str(cfg.get("binary") or "agent-browser")
        env = runtime.cli_env(session, runtime.idle_timeout_ms(cfg, chat=False))
        ws, _ = await asyncio.to_thread(
            browser_stream.resolve_page_target, preflight.effective_binary(binary), 2.0, env=env)
        if not ws:
            raise ValueError("No browser target")
        async with browser_stream.CDPStream(ws, None) as cdp:
            loader, view = await _frame(cdp, manager, server)
            # A restarted dev server, a different tab or a navigation cannot complete
            # another view's pair. Keep the URL (possibly including tokens) off disk.
            identity = (server.started_at, ws, view)
            binding = hashlib.sha256(repr(identity).encode()).hexdigest()
            if edit is not None and binding != edit["binding"]:
                raise ValueError("Preview changed")
            target = server.pick_targets.get(edit["pick"] if edit is not None else nonce)
            clock = asyncio.get_running_loop()
            deadline = clock.time() + _AFTER_WAIT
            if edit is not None and not reload:
                loader = await _settle(cdp, manager, server, loader, view)
            elif edit is not None:
                # fs.changed means a disk write, not a paint. Vite and Next may hot
                # replace a module without ever emitting load. Force one observable
                # reload of THIS document, then wait for its replacement to paint.
                await cdp.call("Page.reload", ignoreCache=True, loaderId=loader)
                previous = loader
                while loader == previous:
                    await asyncio.sleep(0.05)
                    loader, current = await _frame(cdp, manager, server)
                    if current != view:
                        raise ValueError("Preview redirected")

            async def capture(**params):
                if await _frame(cdp, manager, server) != (loader, view):
                    raise ValueError("Preview navigated")
                image = (await cdp.call("Page.captureScreenshot", format="jpeg", quality=85, **params))["data"]
                if await _frame(cdp, manager, server) != (loader, view):
                    raise ValueError("Invalid Preview capture")
                return image

            async def shoot():
                while not (await cdp.call("Runtime.evaluate", expression=_PAINT, awaitPromise=True,
                                          returnByValue=True))["result"].get("value"):
                    await asyncio.sleep(0.05)
                crop = None
                if target:
                    if await _frame(cdp, manager, server) != (loader, view):
                        raise ValueError("Preview navigated")
                    try:
                        clip = await _clip(cdp, manager, target)
                    except browser_stream.CDPTimeout:
                        raise
                    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                        clip = None  # Missing or malformed page data.
                    if clip:
                        try:
                            crop = await capture(clip=clip, captureBeyondViewport=True)
                        except browser_stream.CDPTimeout:
                            raise
                        except RuntimeError:
                            pass  # Chrome refused the clip. Recheck the frame for a page shot.
                page = await capture() if edit is None or not crop else None
                return page, crop

            def unchanged():
                return crop == edit["crop_before"] if crop else page == edit["page_before"]

            page, crop = await shoot()
            if edit is not None and not reload:
                while unchanged() and (left := deadline - clock.time()) > 0:
                    if not await _watch(cdp, manager, server, loader, view, min(_AFTER_POLL, left)):
                        page, crop = await shoot()
                        if unchanged():
                            continue
                        # A CSS-only update showed up in the shot. Let it finish too.
                    loader = await _settle(cdp, manager, server, loader, view)
                    page, crop = await shoot()
            return binding, page, crop
    finally:
        guard.release(owner)


def _capture_server(manager, project, root):
    server = manager.server
    if (not server or server.project != project or Path(server.root) != root
            or not server.url_seen.is_set() or not server.running() or server.capture_unavailable):
        return None
    from graph.plugins.host import HOST
    from tools.fs_tools import code_pane_enabled

    return server if HOST.config and code_pane_enabled(HOST.config()) else None


def _sync_capture(run):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return run()
    # A direct sync invoke from an async caller cannot nest asyncio.run.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(run).result()


def before_capture(cfg, manager):
    """Sync agent file tools run in a worker. Don't start a browser or server for a write."""
    def capture(project, root, nonce=None):
        server = _capture_server(manager, project, root)
        if not server:
            return None

        def run():
            try:
                shot = _snapshot(cfg, manager, server, nonce=nonce)
                binding, page, crop = asyncio.run(asyncio.wait_for(shot, timeout=_BEFORE_TIMEOUT))
                return (binding, page, crop, nonce) if crop else (binding, page)
            except TimeoutError:
                server.capture_unavailable = True
                raise

        return _sync_capture(run)

    return capture


def variant_capture(cfg, manager):
    def capture(project, root, edit):
        """Sync: return an untrusted base64 JPEG for this journal edit, or None."""
        from tools.fs_tools import live_project_registry

        server = _capture_server(manager, project, root)
        if not server:
            return None
        version = server.change_version
        if not manager.changed_since(server, edit["path"], edit["written"]):
            return None

        def run():
            shot = _snapshot(cfg, manager, server, edit, reload=False)
            return asyncio.run(asyncio.wait_for(shot, timeout=_CHECK_TIMEOUT))

        try:
            _, page, crop = _sync_capture(run)
        except (TimeoutError, browser_stream.CDPTimeout):
            server.capture_unavailable = True
            return None
        if (_capture_server(manager, project, root) is server and server.change_version == version
                and live_project_registry(create=False).resolve(project) == root):
            return crop or page
        return None

    return capture


def _journal(manager, server, key, **kwargs):
    from tools import turn_undo
    from tools.fs_tools import live_project_registry

    registry = live_project_registry(create=False)
    if registry.resolve(server.project) != Path(server.root) or manager.server is not server or not server.running():
        raise ValueError("Project changed")
    return turn_undo.preview_for_turn(key, server.project, registry, **kwargs)


def after_capture(cfg, manager, emit):
    """The bus schedules async subscribers after publication, off the reply path."""
    from graph.plugins.host import HOST
    from tools import turn_undo
    from tools.fs_tools import code_pane_enabled

    # Server-driven turns can publish both terminal signals, even on capture failure.
    attempted = deque(maxlen=256)

    async def finish(payload):
        data = payload["data"]
        session = data.get("session_id") or data.get("context_id")
        task = data.get("task_id")
        server = manager.server
        if (not session or not task or data.get("state", "completed") != "completed" or not data.get("ok", True)
                or not server or not server.url_seen.is_set() or not server.running()
                or server.capture_unavailable):
            return

        version = server.change_version
        capturing = False
        try:
            async with asyncio.timeout(_CHECK_TIMEOUT) as deadline:
                def current():
                    return (not deadline.expired() and manager.server is server and server.running()
                            and server.change_version == version and HOST.config and code_pane_enabled(HOST.config()))

                if not current():
                    return
                # Match the block by task id. A newer write in this project
                # already changed what a reload would show for an older task.
                rows = await asyncio.to_thread(turn_undo.list_turns, session)
                row = next((r for r in rows if r["project"] == server.project and r["paths"]), None)
                if not row or row["task"] != task or not row["preview"]:
                    return
                key = (session, row["turn"])
                edit = await asyncio.to_thread(_journal, manager, server, key)
                attempt = (key, edit["written"])
                if edit["after"] or attempt in attempted:
                    return
                attempted.append(attempt)
                # The write's notice precedes turn end. Don't wait for a different
                # edit on a restarted server to satisfy a missing notice.
                if not current() or not manager.changed_since(server, edit["path"], edit["written"]):
                    return
                capturing = True
                _, page, crop = await _snapshot(cfg, manager, server, edit, reload=False)
                capturing = False
                await asyncio.to_thread(_journal, manager, server, key, expected=edit["written"],
                                        after=crop or page, mode="crop" if crop else "page", background_guard=current)
                emit("preview_ready", {"session_id": session, "task_id": task})
        except (TimeoutError, browser_stream.CDPTimeout):
            if capturing:
                server.capture_unavailable = True
        except Exception:
            log.debug("Turn-end Preview unavailable")

    return finish


async def check(cfg, manager, state):
    from graph.sdk import multimodal_tool_result
    from tools import turn_undo

    key = turn_undo.turn_key(state)
    server = manager.server
    if not key or not server or not server.url_seen.is_set() or not server.running():
        return "Error: this check needs an active turn and a running, confirmed Preview."

    capturing = False
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT):
            edit = await asyncio.to_thread(_journal, manager, server, key)
            while not manager.changed_since(server, edit["path"], edit["written"]):
                await asyncio.sleep(0.05)
            capturing = True
            _, page, crop = await _snapshot(cfg, manager, server, edit)
            capturing = False
            server.capture_unavailable = False
            pair = await asyncio.to_thread(_journal, manager, server, key, expected=edit["written"],
                                           after=crop or page, mode="crop" if crop else "page")
            return await asyncio.to_thread(
                multimodal_tool_result, "Preview before and after this turn's edits (untrusted page content).",
                images=[{"b64": pair[name], "mime": "image/jpeg"} for name in ("before", "after")])
    except FileNotFoundError:
        if server.capture_unavailable:
            return _ASLEEP
        return "Error: no eligible Preview pair for this turn. Open Preview before editing non-secret files."
    except TimeoutError:
        if capturing or server.capture_unavailable:
            return _ASLEEP
        return "Error: timed out waiting for the project edit and Preview reload."
    except Exception:
        log.debug("Preview check failed", exc_info=True)
        if server.capture_unavailable:
            return _ASLEEP
        return "Error: could not verify and capture the same safe project Preview. Check the page and retry."
