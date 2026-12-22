"""Engineer self-check on the shared Preview target, scoped to one undo turn."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import browser_stream, preflight, runner, runtime

log = logging.getLogger("protoagent.plugins.agent_browser")
_CHECK_TIMEOUT = 15.0
_BEFORE_TIMEOUT = 5.0
_ASLEEP = "Error: Preview screenshots are timing out; the display may be asleep."
_PAINT = """(async () => {
    if (document.readyState !== 'complete') return false;
    await document.fonts.ready;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return true;
})()"""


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


async def _snapshot(cfg, manager, server, expected=None):
    """Attach without starting another screencast or changing the panel's viewport."""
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
            if expected is not None:
                if binding != expected:
                    raise ValueError("Preview changed")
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
            while not (await cdp.call("Runtime.evaluate", expression=_PAINT, awaitPromise=True,
                                      returnByValue=True))["result"].get("value"):
                await asyncio.sleep(0.05)
            if await _frame(cdp, manager, server) != (loader, view):
                raise ValueError("Preview navigated")
            image = (await cdp.call("Page.captureScreenshot", format="jpeg", quality=85))["data"]
            if await _frame(cdp, manager, server) != (loader, view):
                raise ValueError("Invalid Preview capture")
            return binding, image
    finally:
        guard.release(owner)


def before_capture(cfg, manager):
    """Sync agent file tools run in a worker. Don't start a browser or server for a write."""
    def capture(project, root):
        server = manager.server
        if (not server or server.project != project or Path(server.root) != root
                or not server.url_seen.is_set() or not server.running()):
            return None
        if server.capture_unavailable:
            # A capture already timed out on this server. Don't make every edit wait.
            return None
        from graph.plugins.host import HOST
        from tools.fs_tools import code_pane_enabled

        if not HOST.config or not code_pane_enabled(HOST.config()):
            return None

        def run():
            try:
                return asyncio.run(asyncio.wait_for(_snapshot(cfg, manager, server), timeout=_BEFORE_TIMEOUT))
            except TimeoutError:
                server.capture_unavailable = True
                raise

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return run()
        # A direct sync invoke from an async caller cannot nest asyncio.run.
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(run).result()

    return capture


async def check(cfg, manager, state):
    from graph.sdk import multimodal_tool_result
    from tools import turn_undo
    from tools.fs_tools import live_project_registry

    key = turn_undo.turn_key(state)
    server = manager.server
    if not key or not server or not server.url_seen.is_set() or not server.running():
        return "Error: this check needs an active turn and a running, confirmed Preview."

    def journal(**kwargs):
        registry = live_project_registry(create=False)
        if registry.resolve(server.project) != Path(server.root) or manager.server is not server or not server.running():
            raise ValueError("Project changed")
        return turn_undo.preview_for_turn(key, server.project, registry, **kwargs)

    capturing = False
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT):
            edit = await asyncio.to_thread(journal)
            while not manager.changed_since(server, edit["path"], edit["written"]):
                await asyncio.sleep(0.05)
            capturing = True
            _, after = await _snapshot(cfg, manager, server, edit["binding"])
            capturing = False
            server.capture_unavailable = False
            pair = await asyncio.to_thread(journal, expected=edit["written"], after=after)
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
