"""Browser panel console view (ADR 0026) — a **fully drivable** browser viewport.

A live **CDP screencast** (event-driven JPEG frames, not a screenshot poll) is bridged
from the agent-browser Chrome to a ``<canvas>`` over a **gated same-origin WebSocket**,
and operator mouse / keyboard / scroll are forwarded back via ``Input.dispatch*`` — so
you can actually click, type, and scroll the page, alongside the agent. It rides the
fleet proxy (all bytes are same-origin), so it works on the host AND a remote member.
Streaming/input lives in ``browser_stream``; this file is the page + the routes.

Self-contained vanilla JS (no build step). Every fetch / link is derived from
``base = location.pathname.split("/plugins/")[0]`` (="" on the host, ``/agents/<slug>``
when proxied) so the page is same-origin + slug-aware (the token/theme handshake).

**Where the auth actually is.** The page route is public *chrome* by design: the host
auto-exempts every manifest ``views[].path`` from the operator bearer gate, because the
console iframes it with a plain navigation that cannot carry a header. So the page is
deliberately not the boundary — the CAPABILITY is:

* ``POST /nav`` and ``POST /stream-ticket`` live under ``/api/plugins/agent_browser`` and
  ride the host's operator-bearer gate, so only an authenticated console can drive the
  browser or mint a ticket;
* ``WS /stream`` self-gates with a single-use, short-lived ticket from that gated route,
  because the host's auth middleware is HTTP-only and does not cover WS handshakes.

The standalone repo's last unreleased change (#21) added a THIRD thing here — a
signed-cookie gate on a ``/panel/dash`` alias — and #3451 removed it rather than vendor
it. It keyed off ``cfg["require_auth"]``, which neither the manifest nor the host ever
set, so it could never fire; and had it fired it would have guarded nothing, since the
public ``/panel`` sibling serves byte-identical HTML and the host's public-path match is
a PREFIX match (``/plugins/agent_browser/panel`` exempts ``/panel/dash`` too). ``dash``
was itself a leftover name from the retired ``full`` dashboard-embed mode. A gate that
cannot fire — and that an operator could reasonably read as "the panel is protected" —
is worse than none.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from collections import defaultdict
from urllib.parse import urlsplit

# Module-scope fastapi imports (the host always provides fastapi; __init__.py catches
# ImportError so the tools still serve if the panel can't import).
from fastapi import APIRouter, Body, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from . import browser_stream, display, pick, preflight, preview, runtime
from .runtime import bad_operand, flag, launch_flags, number

log = logging.getLogger("protoagent.plugins.agent_browser")


def _require_preview_operator(request: Request) -> None:
    """Only a verified human operator can approve a process launch.

    Reuses the decision routes' check: the auth middleware stamps a human principal for the
    console bearer, a paired phone, or a hub-proxied request whose single-use delegation it
    verified (signature, expiry, replay, this member, this method and path). The bare fleet
    token, agent devices and federation callers stay non-human and get 403. A hub that marked
    the turn behind its credential as unable to approve narrows it here too."""
    from graph.middleware.request_context import caller_may_approve
    from operator_api.decision_routes import _require_human_operator

    _require_human_operator(request)
    if not caller_may_approve():
        raise HTTPException(status_code=403, detail="Preview requires a direct operator credential")


def _minting_device(request) -> str | None:
    """The paired device behind the gated ticket-mint call (ADR 0121 D5), or None."""
    try:
        from a2a_impl.socket_guard import request_device_id
    except ImportError:  # host-free tests / an older host: no device to record
        return None
    return request_device_id(request)


def _bind_device(ws, device_id: str | None) -> None:
    """Tie the redeemed socket to the device that minted its ticket, so the host's
    ``DeviceSocketGuard`` closes it when that device is revoked or expires."""
    if not device_id:
        return
    try:
        from a2a_impl.socket_guard import bind_device
    except ImportError:
        return
    bind_device(ws, device_id)


async def _apply_device(cdp, device) -> None:
    """Apply a Preview preset to one stream: its CSS size, or back to the panel for ``fit``."""
    await cdp.set_device(preview.preset_size(device), preview.PRESET_FRAME_DPR)


def _follow_device(cdp):
    """Subscribe ``cdp`` to the session's preset changes. A change can come from any thread
    (a route's worker thread, a tool), so it is handed to this stream's loop."""
    loop = asyncio.get_running_loop()

    def on_change(device):
        def run():
            task = loop.create_task(_apply_device(cdp, device))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # never "never retrieved"
        loop.call_soon_threadsafe(run)

    return preview.MANAGER.subscribe(on_change)


STALLED = "The browser stopped drawing after the display slept."


class _Recovery:
    """One automatic attempt per shared browser until a viewer sees it draw."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.auto_tried = False
        # Also identifies the browser generation, so a late stall or frame from
        # the old target cannot spend or reset the replacement's attempt.
        self.relaunch: asyncio.Task | None = None


_recoveries = defaultdict(_Recovery)


def _only_preview_page(pages: list[dict] | None, stalled: str) -> bool:
    """Check both the probe and the latest target list in case the page navigated.
    Unlike /nav, closing a browser requires an exact host match, even on loopback."""
    if not pages or len(pages) != 1:
        return False
    server = preview.MANAGER.state().get("server")
    if not server or not server.get("running"):
        return False

    def origin(url):
        if not isinstance(url, str):
            return None
        try:
            p = urlsplit(url)
            if p.hostname and p.scheme in ("http", "https"):
                port = p.port if p.port is not None else (443 if p.scheme == "https" else 80)
                return p.scheme, p.hostname, port
        except ValueError:
            pass
        return None

    expected = origin(server.get("url"))
    return expected is not None and expected == origin(stalled) == origin(pages[0].get("url"))


def _stalled_message(pages: int | None) -> dict:
    """The panel's "can't draw" card: what happened, the Reopen browser action, and that it
    closes the open pages (``pages`` None = couldn't count them)."""
    what = f"the {pages} open pages" if pages and pages > 1 else "the open pages"
    return {"t": "stalled", "msg": STALLED, "action": "Reopen browser",
            "detail": f"Reopen browser closes {what} and opens this one again."}


def build_panel_router(cfg: dict | None):
    cfg = cfg or {}
    home = str(cfg.get("home_url") or "").strip()
    router = APIRouter()

    # A safe JS string literal for `const HOME=__HOME_URL__;`. json.dumps handles quote/
    # backslash escaping; the `<` → < step stops a `</script>` in the value from
    # closing the inline script tag in the HTML parser (still the same string in JS).
    home_literal = json.dumps(home).replace("<", "\\u003c")

    @router.get("/panel")
    async def _panel():
        return HTMLResponse(_INTERACTIVE_PAGE.replace("__HOME_URL__", home_literal))

    return router


def build_panel_data_router(cfg: dict | None):
    """The panel DATA/ACTION routes — mounted under ``/api/plugins/agent_browser``.
    The HTTP routes (``POST /nav``, ``POST /stream-ticket``) inherit the operator bearer
    gate (plugin-view rule 2), so nobody who lacks the bearer can drive the browser or
    mint a stream ticket.

    ``WS /stream`` is the exception the host forces on us: its auth middleware is
    HTTP-only and does NOT cover WebSocket handshakes, so the WS gates itself with the
    single-use ticket that ``POST /stream-ticket`` (which IS gated) hands out."""
    cfg = cfg or {}
    binary = str(cfg.get("binary") or "agent-browser")
    # A hand-written config reaches here raw (`type: number` only validates Settings
    # edits): a non-numeric value used to raise and leave the panel unmounted.
    timeout = number(cfg, "timeout_s", 60.0, positive=True)
    quality = number(cfg, "stream_quality", 80, cast=int)

    router = APIRouter()

    autofetch = flag(cfg, "cli_autofetch", True)
    main_idle_ms = runtime.idle_timeout_ms(cfg, chat=False)

    def _env() -> dict[str, str]:
        """The panel drives — and streams — the instance's MAIN session, the same one the
        tools' `shared` scope uses: the one helper, passed explicitly to every subprocess
        rather than left to env inheritance (which put every instance on the CLI's
        "default" Chrome). Resolved per request, so an operator AGENT_BROWSER_SESSION set
        after mount is still honoured."""
        return runtime.cli_env(runtime.shared_session_name(), main_idle_ms)

    def _run(*args: str) -> tuple[int, str]:
        # The same resolution as the tools: PATH > pinned path > the fetched CLI, and the
        # pinned download on first use (the panel's Start button is a use).
        exe = preflight.cli_for_run(binary, autofetch=autofetch)
        try:
            env = _env()
            p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, env=env)
            out = (p.stderr or p.stdout or "").strip()
            if p.returncode != 0 and (locked := runtime.profile_in_use_error(out, cfg, env["AGENT_BROWSER_SESSION"])):
                return p.returncode, locked.removeprefix("Error: ")
            return p.returncode, out
        except OSError:
            # Missing OR unstartable (FileNotFoundError covers both, PermissionError the
            # latter). Say what to DO about it — the same sentence the operator's setup
            # banner carries — instead of a bare "not on PATH" in a toolbar toast.
            return 127, preflight.hint(preflight.probe(cfg)) or f"{binary!r} could not be started"
        except subprocess.TimeoutExpired:
            return 124, "timed out"

    # ── interactive stream: a single-use ticket (gated) + the WS bridge (self-gated) ──
    @router.post("/stream-ticket")
    async def _stream_ticket(request: Request):
        """Mint a single-use ticket for the interactive WS. HTTP, so it rides the
        host's operator-bearer gate — only an authenticated console reaches it. The
        minting phone (if it is one) rides along, so the socket closes when it's revoked."""
        return JSONResponse({"ticket": browser_stream.mint_ticket(_minting_device(request))})

    def _resolve_page():
        """The shared session's streamable page (blocking — run it off the event loop)."""
        return browser_stream.resolve_page_target(preflight.effective_binary(binary), timeout, env=_env())

    async def _attach(recovery: _Recovery):
        current = recovery.relaunch
        if current is None or current.done():
            target = await asyncio.to_thread(_resolve_page)
            if current is recovery.relaunch:
                return current, target
        # A relaunch started before or during the lookup. Wait for its new page.
        current = recovery.relaunch
        return current, await asyncio.shield(current)

    @router.websocket("/stream")
    async def _stream(ws: WebSocket):
        """Interactive viewport: CDP screencast frames out (binary JPEG), operator
        input in (JSON → ``Input.dispatch*``). A Preview client sends {t:"pick",x,y}
        instead of a click, {t:"pick-area",x,y,w,h} for a drag in CSS pixels,
        or {t:"pick-mode",enabled:true} to intercept left clicks.
        One sender drains frames, navigation state and non-coalesced pick replies."""
        ok, device_id = browser_stream.redeem_ticket(ws.query_params.get("ticket", ""))
        if not ok:
            await ws.close(code=1008)  # policy violation: missing/replayed/expired ticket
            return
        _bind_device(ws, device_id)  # ADR 0121 D5: a revoked phone's viewport closes too
        await ws.accept()
        recovery = _recoveries[runtime.shared_session_name()]
        current, (page_ws, note) = await _attach(recovery)
        if not page_ws:
            # A setup problem gets the setup sentence (install the CLI / install Chrome);
            # "no session" / "no page open" pass through as the normal states they are.
            await ws.send_json({"t": "error", "msg": await asyncio.to_thread(preflight.explain_note, note, cfg)})
            await ws.close()
            return
        # Coalescing delivery: on_frame just stashes the NEWEST frame and signals; a sender
        # task drains it. Under load this DROPS stale frames instead of letting ws.send_bytes
        # block — the backpressure buildup was what stalled the socket (frozen frames → the
        # proxy idle-closes it → the "live" dot flaps offline).
        latest: dict = {"jpeg": None, "wh": None, "nav": None}
        pending = asyncio.Event()
        picks = asyncio.Queue(maxsize=8)

        async def on_frame(jpeg: bytes, md: dict):
            nonlocal drew
            if not drew:
                drew = True
                if current is recovery.relaunch:
                    recovery.auto_tried = False
            latest["jpeg"] = jpeg
            latest["wh"] = (md.get("deviceWidth"), md.get("deviceHeight"))
            pending.set()

        async def on_nav(state: dict):
            # Where the tab went (agent open / link click / form submit / redirect /
            # back-forward) → the address bar + back/forward state. Stashed like a frame and
            # sent by the one sender, so it never races a frame write on the socket.
            latest["nav"] = state
            pending.set()

        async def sender():
            sent_wh = None
            sent_nav = None
            try:
                while True:
                    await pending.wait()
                    pending.clear()
                    while not picks.empty():
                        await ws.send_json(picks.get_nowait())
                    nav = latest["nav"]
                    if nav is not None and nav != sent_nav:
                        sent_nav = nav
                        await ws.send_json({"t": "nav", **nav})
                    jpeg, wh = latest["jpeg"], latest["wh"]
                    if jpeg is None:
                        continue
                    latest["jpeg"] = None   # a nav-only wake must not resend the last frame
                    if wh != sent_wh:
                        sent_wh = wh
                        await ws.send_json({"t": "meta", "w": wh[0], "h": wh[1]})
                    await ws.send_bytes(jpeg)
            except Exception:  # noqa: BLE001 — client gone / cancelled on teardown
                pass

        async def reopen(url: str, *, automatic: bool) -> bool:
            async with recovery.lock:
                if current is not recovery.relaunch:
                    return True  # another viewer is already replacing this browser
                if automatic:
                    pages = await asyncio.to_thread(browser_stream.open_pages, page_ws, timeout)
                    if drew:  # a late first frame beat the page count
                        return False
                if not automatic or (not recovery.auto_tried and _only_preview_page(pages, url)):
                    recovery.auto_tried = True
                    recovery.relaunch = asyncio.create_task(_relaunch(url))
                    return True
            await picks.put(_stalled_message(len(pages) if pages is not None else None))
            pending.set()
            return False

        send_task = None
        unsubscribe = None
        recv = None
        watch = None
        last_url = ""
        size = None  # the panel's last resize. It reports only changes, so a relaunched page needs it again
        try:
            while True:
                drew = False
                async with browser_stream.CDPStream(page_ws, on_frame, quality=quality, nav_cb=on_nav) as cdp:
                    await cdp.start_screencast()
                    if send_task is None:
                        send_task = asyncio.create_task(sender())
                    # A browser open when a Mac's display slept never draws again
                    # (display.py): no first frame although the page answers. A stream
                    # without the check (a test double) just isn't watched.
                    check = getattr(cdp, "stopped_drawing", None)
                    watch = asyncio.create_task(check()) if check else None
                    picker = pick.Picker(cdp, preview.MANAGER)
                    picking = False
                    # Preview device presets (preview.py): the session's preset pins this stream's
                    # viewport now and on every later change, from the panel, a route or a tool.
                    unsubscribe = _follow_device(cdp)
                    if size is not None:
                        await cdp.dispatch(size)
                    if preview.MANAGER.device != preview.FIT:   # fit = the panel's own resize path
                        await _apply_device(cdp, preview.MANAGER.device)
                    while True:
                        # race operator input against the CDP socket dying — if the page target
                        # goes away, break so the client reconnects to the live page fast.
                        # recv is kept across turns: a finished stall check must not drop input.
                        if recv is None:
                            recv = asyncio.create_task(ws.receive_json())
                        done, _ = await asyncio.wait({recv, cdp.reader_task} | ({watch} if watch else set()),
                                                     return_when=asyncio.FIRST_COMPLETED)
                        if watch is not None and watch in done:
                            stalled = None if watch.cancelled() or watch.exception() else watch.result()
                            watch = None
                            if stalled:
                                last_url = stalled
                                if await reopen(stalled, automatic=True):
                                    break
                            continue
                        if recv not in done:
                            break
                        msg = recv.result()
                        recv = None
                        if isinstance(msg, dict) and msg.get("t") == "reopen":
                            last_url = last_url or str((latest["nav"] or {}).get("url") or "")
                            await reopen(last_url, automatic=False)
                            break
                        if isinstance(msg, dict):
                            kind = msg.get("t")
                            if kind == "pick-mode":
                                was_picking = picking
                                picking = msg.get("enabled") is True
                                try:
                                    if picking:
                                        server = await picker.prepare()  # Replay loaded maps before the first click.
                                        if not was_picking:
                                            pick.warm_design(server.root)
                                    else:
                                        await picker.disable()
                                except (RuntimeError, ValueError):
                                    pass  # A click will retry setup and report any failure.
                                continue
                            click = picking and kind == "mouse" and msg.get("button", "left") == "left"
                            if click and msg.get("action") == "up":
                                continue
                            if kind == "pick-locate":
                                # Where the numbered badges' elements are now (scroll, edit, reload).
                                try:
                                    reply = await picker.locate(msg.get("picks"))
                                except Exception:  # noqa: BLE001 — unverifiable: the host hides every badge
                                    reply = {"t": "pick-locate", "rects": {}, "viewport": [1, 1]}
                                if type(msg.get("request")) is int:
                                    reply["request"] = msg["request"]
                                await picks.put(reply)
                                pending.set()
                                continue
                            if kind in ("pick", "pick-hover", "pick-area") or (click and msg.get("action") == "down"):
                                try:
                                    if kind == "pick-area":
                                        reply = await picker.pick_area({k: msg[k] for k in ("x", "y", "w", "h")})
                                    else:
                                        action = picker.inspect if kind == "pick-hover" else picker.pick
                                        reply = await action(float(msg.get("x", -1)), float(msg.get("y", -1)),
                                                             path=msg.get("path"), move=msg.get("move"),
                                                             handle=msg.get("handle"))
                                except Exception:  # Bad point, detached node or expired Preview. Keep driving.
                                    reply = {"t": "pick-error", "msg": "Could not pick this Preview element."}
                                if type(msg.get("request")) is int:
                                    reply["request"] = msg["request"]
                                await picks.put(reply)
                                pending.set()
                                continue
                        if isinstance(msg, dict) and msg.get("t") == "device":
                            # Through the session, so every open viewport follows (and a reconnect
                            # keeps it); the listener above applies it to this stream.
                            await asyncio.to_thread(preview.MANAGER.set_device, msg.get("name"))
                            continue
                        if isinstance(msg, dict) and msg.get("t") == "resize":
                            size = msg
                        await cdp.dispatch(msg)
                if unsubscribe:
                    unsubscribe()
                    unsubscribe = None
                if watch is not None:
                    watch.cancel()
                    watch = None
                if current is recovery.relaunch:
                    break
                # A peer's close can finish reader_task before our own stall check.
                # Join the same launch even then, without cancelling it on disconnect.
                current = recovery.relaunch
                page_ws, note = await asyncio.shield(current)
                if not page_ws:
                    await ws.send_json({"t": "error", "msg": await asyncio.to_thread(preflight.explain_note, note, cfg)})
                    await ws.close()
                    return
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001 — a CDP/stream fault must not take down the worker
            log.exception("[agent_browser] interactive stream failed")
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        finally:
            if unsubscribe:
                unsubscribe()
            for task in (send_task, recv, watch):
                if task is not None:
                    task.cancel()

    async def _relaunch(url: str) -> tuple[str | None, str]:
        """Close the shared session, wake the display (a no-op when it's on, or off macOS),
        reopen ``url`` and find its page: a browser launched after the wake draws again
        (display.py). Blocking CLI + display calls run off the event loop, as tools.py does."""
        await asyncio.to_thread(_run, "close")
        await asyncio.to_thread(display.wake_if_asleep)
        target = [url] if url and url != "about:blank" and not bad_operand(url=url) else []
        rc, err = await asyncio.to_thread(lambda: _run(*launch_flags(cfg), "open", *target))
        if rc != 0:
            return None, err
        return await asyncio.to_thread(_resolve_page)

    # ── Workspace Preview session (preview.py) — gated HTTP like /nav ─────────────
    @router.get("/preview")
    async def _preview_state():
        return JSONResponse(preview.MANAGER.state())

    @router.post("/preview/project")
    async def _preview_project(body: dict = Body(...)):
        """The Code pane's current project. A different project ends the old preview
        session (its dev server stops)."""
        project = str(body.get("project") or "").strip()
        return JSONResponse(await asyncio.to_thread(preview.MANAGER.bind_project, project))

    @router.post("/preview/device")
    async def _preview_device(body: dict = Body(...)):
        dev = await asyncio.to_thread(preview.MANAGER.set_device, body.get("device"))
        if dev is None:
            return JSONResponse({"ok": False, "error": f"unknown device {body.get('device')!r}"},
                                status_code=400)
        return JSONResponse({"ok": True, **preview.MANAGER.state()})

    @router.get("/preview/command", dependencies=[Depends(_require_preview_operator)])
    def _preview_command():
        try:
            return JSONResponse(preview.MANAGER.console_command(), headers={"Cache-Control": "no-store"})
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except preview.NoPreviewCommand as exc:
            # Nothing to run (no usable dev script, no index.html): the Start card offers
            # "Ask Engineer" instead of a Start button.
            raise HTTPException(status_code=404, detail={"code": "no_preview_command",
                                                         "reason": str(exc)}) from exc
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/preview/start", dependencies=[Depends(_require_preview_operator)])
    def _preview_start(command: str = Body(...), package_json_revision: str = Body(...)):
        try:
            state = preview.MANAGER.start_confirmed(command, package_json_revision)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Could not launch the dev server") from exc
        return JSONResponse({"ok": True, **state})

    @router.post("/preview/stop")
    async def _preview_stop():
        stopped = await asyncio.to_thread(preview.MANAGER.stop)
        return JSONResponse({"ok": True, "stopped": stopped, **preview.MANAGER.state()})

    @router.post("/nav")
    async def _nav(body: dict = Body(...)):
        """Drive the viewport from the toolbar: open <url> / back / forward / reload."""
        action = str(body.get("action", "")).strip().lower()
        url = str(body.get("url", "")).strip()
        if action == "open":
            if not url:
                return JSONResponse({"ok": False, "error": "url required"})
            # The SAME argv guard the tools use (CWE-88): this url lands in the CLI's argv,
            # and the CLI reads options anywhere in it — `--profile=/tmp/x` or `--headed`
            # would set a launch flag. The bearer gate limits WHO can call /nav; it doesn't
            # make the value safe.
            if (bad := bad_operand(url=url)):
                return JSONResponse({"ok": False, "error": bad})
            # The Code pane's Preview opens the dev server once per run; a page the shared
            # session already shows on that origin (an app route, its state) is left alone.
            if body.get("unless_on_origin"):
                rc, cur = await asyncio.to_thread(lambda: _run("get", "url"))
                if rc == 0 and _same_origin(cur, url):
                    return JSONResponse({"ok": True, "error": "", "skipped": True})
            # launch flags (headed/profile/stealth/…) so a session started from the panel
            # matches one the agent opens.
            rc, err = await asyncio.to_thread(lambda: _run(*launch_flags(cfg), "open", url))
        elif action in ("back", "forward", "reload"):
            rc, err = await asyncio.to_thread(lambda: _run(action))
        else:
            return JSONResponse({"ok": False, "error": f"bad action {action!r}"})
        return JSONResponse({"ok": rc == 0, "error": "" if rc == 0 else err[:300]})

    return router


_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def _same_origin(current: str, url: str) -> bool:
    """``current`` (the CLI's ``get url`` output) is on ``url``'s scheme, host and port;
    the loopback names count as one host."""
    page = next((w for w in str(current or "").split() if w.startswith(("http://", "https://"))), "")
    if not page:
        return False

    def origin(u: str):
        try:
            p = urlsplit(u)
            host = (p.hostname or "").lower()
            return (p.scheme, "localhost" if host in _LOOPBACK else host, p.port)
        except ValueError:
            return None
    a, b = origin(page), origin(url)
    return a is not None and a == b


# ── the interactive browser panel: a live, drivable CDP-screencast viewport ─────
# A <canvas> fed JPEG frames over the gated WS (browser_stream bridges CDP screencast),
# with mouse/keyboard/scroll forwarded back as Input.dispatch*. Chrome is the protoLabs
# design system (plugin-kit CSS + .pl-* components); the viewport canvas itself is a
# bespoke domain surface (theme the frame around it, not the pixels).
_INTERACTIVE_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Browser</title>
<link id="dskit" rel="stylesheet" href="">
<script>
// Same-origin base: "" on the host, "/agents/<slug>" through the fleet proxy. Prefix
// EVERY fetch / asset with it (the kit does this for us via apiUrl/apiFetch).
const BASE=location.pathname.split("/plugins/")[0];
document.getElementById("dskit").href=BASE+"/_ds/plugin-kit.css";
// ?embed=preview — the Code pane's Preview tab (docs/design/engineer-workspace.md §4.4) hosts
// this SAME stream client inside its own bar (address, Reload, size, Pick), so the panel's
// toolbar steps aside and the homepage is never auto-opened over the dev server.
const EMBED=new URLSearchParams(location.search).get("embed")==="preview";
if(EMBED) document.documentElement.classList.add("embed");
</script>
<style>
  html,body{margin:0;height:100%;background:var(--pl-color-bg);color:var(--pl-color-fg);
    font-family:var(--pl-font-sans);font-size:13px}
  .bar{height:38px;display:flex;align-items:center;gap:6px;padding:0 10px;
    border-bottom:var(--pl-border-width) solid var(--pl-color-border)}
  .bar .pl-input{flex:1;min-width:0}
  .conn{display:flex;align-items:center;gap:5px;font-size:11px;color:var(--pl-color-fg-muted);white-space:nowrap}
  .dot{width:7px;height:7px;border-radius:50%;display:inline-block;flex:none;
    background:var(--pl-color-fg-muted,#9aa0aa)}
  .dot.ok{background:#22c55e}.dot.err{background:#ef4444}
  .stage{height:calc(100% - 38px);position:relative;background:var(--pl-color-bg-inset);overflow:hidden}
  .embed .bar{display:none}
  .embed .stage{height:100%}
  canvas{width:100%;height:100%;display:block;outline:none;touch-action:none;object-fit:contain}
  #msg{display:none;position:absolute;inset:0;align-items:center;justify-content:center;
    padding:24px;box-sizing:border-box}
  .card{max-width:460px;text-align:center}
  .card .t{font-size:15px;font-weight:600;margin-bottom:8px}
  .card .d{color:var(--pl-color-fg-muted);line-height:1.6}
  .card code{background:var(--pl-color-bg-subtle,rgba(127,127,127,.16));padding:.1em .35em;border-radius:4px}
  .toast{position:absolute;left:12px;right:12px;bottom:12px;padding:8px 10px;border-radius:6px;
    font-size:12px;line-height:1.5;background:var(--pl-color-bg,#111);color:var(--pl-color-fg,#eee);
    border:var(--pl-border-width,1px) solid var(--pl-color-border,#444);box-shadow:0 4px 16px rgba(0,0,0,.25)}
</style></head><body>
  <div class="bar">
    <button id="back" class="pl-btn pl-btn--ghost pl-btn--icon pl-btn--sm" title="Back" onclick="nav('back')" disabled>◀</button>
    <button id="fwd" class="pl-btn pl-btn--ghost pl-btn--icon pl-btn--sm" title="Forward" onclick="nav('forward')" disabled>▶</button>
    <button class="pl-btn pl-btn--ghost pl-btn--icon pl-btn--sm" title="Reload" onclick="nav('reload')">⟳</button>
    <input id="url" class="pl-input" placeholder="example.com — Enter to open" autocomplete="off">
    <button class="pl-btn pl-btn--primary pl-btn--sm" onclick="go()">Go</button>
    <span class="conn"><span id="dot" class="dot"></span><span id="cs">connecting…</span></span>
  </div>
  <div class="stage">
    <canvas id="cv" width="1280" height="800" tabindex="0"></canvas>
    <div id="msg"><div class="card"><div class="t" id="mt"></div><div class="d" id="md"></div></div></div>
    <div id="toast" class="toast" hidden></div>
  </div>
<script type="module">
const BASE=location.pathname.split("/plugins/")[0];
let kit;
try { kit = await import(BASE + "/_ds/plugin-kit.js"); }
catch (e) { kit = { initPluginView(cb){ if(cb) cb(); }, apiFetch:(p,i)=>fetch(BASE+p,i), apiUrl:(p)=>BASE+p }; }
const $=(id)=>document.getElementById(id);
const cv=$("cv"), ctx=cv.getContext("2d");
const HOME=__HOME_URL__;   // configured homepage (blank ⇒ Start opens about:blank, no auto-open)

// ── nav toolbar — reuses the gated HTTP /nav route (agent-browser open/back/…) ──
// The route answers 200 with {ok:false,error} for a failed command (a missing CLI, a
// closed session). SHOW it: swallowing the body left the operator clicking Go against a
// viewport that never changed, with the explanation sitting unread in the response.
async function nav(action,url){
  try{
    const r=await kit.apiFetch("/api/plugins/agent_browser/nav",{method:"POST",
      headers:{"Content-Type":"application/json"},body:JSON.stringify({action,url})});
    const b=await r.json().catch(()=>({}));
    if(b && b.ok===false && b.error){
      // A LIVE page is still on screen (e.g. `back` with no history exits non-zero), so
      // toast it — covering the page with "No page open" would be a lie. Only a panel with
      // no stream gets the empty-state card.
      if(connected){ toast(b.error); } else { setStatus("err","error"); showStart(b.error); }
      return;
    }
  }catch(_){ setStatus("err","offline"); }
  if(!connected) connect();   // a just-created session now has a page to stream
}
function go(){ let u=$("url").value.trim(); if(!u)return; if(!/^https?:\/\//.test(u))u="https://"+u;
  urlDirty=false; nav("open",u); }
window.nav=nav; window.go=go;
$("url").addEventListener("keydown",(e)=>{
  if(e.key==="Enter") go();
  else if(e.key==="Escape"){ urlDirty=false; $("url").value=navView(navState,false,false).value; $("url").blur(); }
});
$("url").addEventListener("input",()=>{ urlDirty=true; });

// ── the address bar follows the tab (server → {t:"nav", url, title, canBack, canForward}) ──
// Every top-frame move — the agent's browser_open, a clicked link, a form submit, a redirect,
// back/forward — arrives as a nav message. Like a real browser's bar it updates live, EXCEPT
// while the operator is mid-edit (focused AND typed since the last nav/Enter/Escape): then
// their text stays put, and the next nav after they leave the bar repaints it.
let navState={url:"",title:"",canBack:false,canForward:false}, urlDirty=false;
function navView(m, barFocused, barDirty){
  const url=String((m&&m.url)||""), title=String((m&&m.title)||"");
  return {
    value: (barFocused && barDirty) ? null : (url==="about:blank" ? "" : url),   // null ⇒ leave the bar alone
    tip: title ? (title + " — " + url) : url,
    docTitle: title ? (title + " · Browser") : "Browser",
    backDisabled: !(m&&m.canBack), fwdDisabled: !(m&&m.canForward),
  };
}
function applyNav(m){
  navState=m;
  const bar=$("url"), v=navView(m, document.activeElement===bar, urlDirty);
  if(v.value!==null){ bar.value=v.value; urlDirty=false; }
  bar.title=v.tip; document.title=v.docTitle;
  $("back").disabled=v.backDisabled; $("fwd").disabled=v.fwdDisabled;
}

function setStatus(s,label){ $("dot").className="dot"+(s?(" "+s):""); $("cs").textContent=label; }
function live(){ return (devW&&devH) ? ("live · "+devW+"×"+devH) : "live"; }  // show the real viewport size
function showMsg(t,html){ $("mt").textContent=t; $("md").innerHTML=html||""; $("msg").style.display="flex"; }
function hideMsg(){ $("msg").style.display="none"; }
let toastTimer=null;
function toast(msg){ const t=$("toast"); t.textContent=String(msg==null?"":msg); t.hidden=false;
  clearTimeout(toastTimer); toastTimer=setTimeout(()=>{ t.hidden=true; },6000); }
// Server-supplied notes (a setup hint, a CLI error) carry filesystem paths and command
// text — escape before they touch innerHTML.
function esc(s){ return String(s==null?"":s).replace(/[&<>"']/g,(c)=>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }

// ── the empty state: a Start button (+ a one-shot auto-open of the homepage) ───
let autoStarted=EMBED;   // embedded in Preview: the dev server, not the homepage
function homeHost(){ try{ return new URL(HOME).host || HOME; }catch(_){ return HOME; } }
function startBrowser(){ nav("open", HOME || "about:blank"); }
window.startBrowser=startBrowser;
const NO_PAGE="No page open";
function showStart(note){
  const label = HOME ? ("Open " + homeHost()) : "Start browser";
  showMsg(NO_PAGE,
    (note ? esc(note) + "<br><br>" : "")
    + '<button class="pl-btn pl-btn--primary pl-btn--sm" onclick="startBrowser()">' + label + '</button>'
    + '<div style="margin-top:12px">or type a URL above, or let the agent drive — <code>browser_open</code>.</div>');
  if(HOME && !autoStarted){ autoStarted=true; startBrowser(); }   // open the configured homepage once
}

// ── a browser that can't draw (open while a Mac's display slept): the server relaunches it
// once by itself when only the running Preview is open; otherwise it asks first,
// because reopening closes every page open in the shared session. ──────────────────
function showStalled(m){
  showMsg(m.msg,
    esc(m.detail) + "<br><br>"
    + '<button class="pl-btn pl-btn--primary pl-btn--sm" onclick="reopenBrowser()">' + esc(m.action||"Reopen browser") + '</button>');
}
function reopenBrowser(){ send({t:"reopen"}); showMsg("Reopening the browser…",""); }
window.reopenBrowser=reopenBrowser;

// ── the interactive stream: mint a ticket (gated) → open the WS → paint frames ──
let ws=null, connected=false, devW=1280, devH=800, retry=null;
function wsUrl(ticket){
  const u=new URL(kit.apiUrl("/api/plugins/agent_browser/stream"), location.href);
  u.protocol = u.protocol==="https:" ? "wss:" : "ws:";      // http→ws, https→wss
  u.searchParams.set("ticket", ticket);
  return u.toString();
}
async function connect(){
  clearTimeout(retry);
  try{
    const r=await kit.apiFetch("/api/plugins/agent_browser/stream-ticket",{method:"POST"});
    const ticket=(await r.json()).ticket;
    ws=new WebSocket(wsUrl(ticket));
    ws.binaryType="arraybuffer";
    ws.onopen=()=>{ connected=true; if(EMBED) pickReply({t:"ready"}); setStatus("ok",live()); sendResize(); setTimeout(sendResize,500); };
    ws.onmessage=onMsg;
    ws.onclose=()=>{ if(EMBED) pickReply({t:"offline"}); connected=false; setStatus("err","offline"); scheduleRetry(); };
    ws.onerror=()=>{ try{ ws.close(); }catch(_){} };
  }catch(_){ setStatus("err","offline"); scheduleRetry(); }
}
function scheduleRetry(){ clearTimeout(retry); retry=setTimeout(connect,1200); }
async function onMsg(ev){
  if(typeof ev.data==="string"){
    let m; try{ m=JSON.parse(ev.data); }catch(_){ return; }
    // Connected to a page whose first picture hasn't come yet.
    if(m.t==="nav" && $("mt").textContent===NO_PAGE && $("msg").style.display!=="none") showMsg("Loading the page…","");
    if(EMBED && m.t==="nav") pickReply({t:"moved"});   // a navigation moves every Preview badge
    if(m.t==="meta"){ if(m.w) devW=m.w; if(m.h) devH=m.h; setStatus("ok",live()); }
    else if(m.t==="nav"){ applyNav(m); }
    else if(EMBED && ["pick","pick-hover","pick-error","pick-locate"].includes(m.t)){ pickReply(m); }
    else if(m.t==="error"){ setStatus("err","no page"); showStart(m.msg); }
    else if(m.t==="stalled"){ setStatus("err","not drawing"); showStalled(m); }
    return;
  }
  try{                                   // binary → a JPEG screencast frame
    const bmp=await createImageBitmap(new Blob([ev.data]));
    if(cv.width!==bmp.width||cv.height!==bmp.height){ cv.width=bmp.width; cv.height=bmp.height; }
    ctx.drawImage(bmp,0,0); bmp.close(); hideMsg(); setStatus("ok",live());
    if(EMBED) pickReply({t:"frame"});   // the page may have moved: the host re-measures its badges
  }catch(_){}
}

// ── input forwarding: canvas events → CDP Input.dispatch* (coords in CSS px) ────
function send(o){ if(ws&&ws.readyState===1) ws.send(JSON.stringify(o)); }
function mods(e){ return {shift:e.shiftKey,ctrl:e.ctrlKey,alt:e.altKey,meta:e.metaKey}; }
// map a client point → page CSS px, accounting for object-fit:contain letterboxing
// (the frame's aspect may differ from the canvas box for a moment after a resize).
function pos(e){ const r=cv.getBoundingClientRect();
  const bw=cv.width||devW, bh=cv.height||devH;              // backing store = frame pixels
  const s=Math.min(r.width/bw, r.height/bh);                // contain scale
  const dw=bw*s, dh=bh*s, ox=(r.width-dw)/2, oy=(r.height-dh)/2;
  return { x:(e.clientX-r.left-ox)/dw*devW, y:(e.clientY-r.top-oy)/dh*devH }; }
// Private channel for the embedded Preview. The host overlay works in fractions
// of the frame; use the same canvas transform as ordinary input in both directions.
let previewOrigin=null;
function toBox(rect,[w,h]){
  const scale=Math.min(cv.clientWidth/w,cv.clientHeight/h);
  return rect.map((v,i)=>{
    const size=i%2 ? h : w, extent=i%2 ? cv.clientHeight : cv.clientWidth;
    return .5+(v-size/2)*scale/extent;
  });
}
function pickReply(reply){
  if(!previewOrigin) return;
  if(reply.cursor) reply.cursor.box=toBox(reply.cursor.rect,reply.cursor.viewport);
  if(reply.rects){
    reply.boxes={};
    for(const [k,r] of Object.entries(reply.rects)) reply.boxes[k]=r ? toBox(r,reply.viewport) : null;
  }
  parent.postMessage({type:"preview-pick-reply",reply},previewOrigin);
}
if(EMBED) window.addEventListener("message",e=>{
  if(e.source!==parent || parent===window) return;
  if(e.data?.type==="protoagent:init") previewOrigin=e.origin;
  if(e.origin!==previewOrigin || e.data?.type!=="preview-pick") return;
  const {t,x,y,w,h,path,handle,move,request,dx,dy,picks}=e.data;
  if(t==="pick-mode"){
    if(connected && typeof e.data.enabled==="boolean") send({t,enabled:e.data.enabled});
    return;
  }
  if(!["pick","pick-area","pick-hover","pick-scroll","pick-locate"].includes(t)) return;
  if(!connected){ if(t!=="pick-scroll") pickReply({t:"pick-error",request}); return; }
  if(t==="pick-locate"){ send({t,request,picks}); return; }
  const r=cv.getBoundingClientRect();
  const point=path || handle ? {} : pos({clientX:r.left+x*r.width,clientY:r.top+y*r.height});
  if(t==="pick-area"){
    const end=pos({clientX:r.left+(x+w)*r.width,clientY:r.top+(y+h)*r.height});
    send({t,request,...point,w:end.x-point.x,h:end.y-point.y});
    return;
  }
  if(t==="pick-scroll"){
    // The host overlay covers the canvas while picking: scroll the page as the
    // canvas wheel would, in page CSS px (a scaled device frame moves more).
    const k=r.width ? pos({clientX:r.left+r.width,clientY:r.top}).x-pos({clientX:r.left,clientY:r.top}).x : 0;
    const f=k>0 ? k/r.width : 1;
    send({t:"wheel",...point,dx:(+dx||0)*f,dy:(+dy||0)*f});
    return;
  }
  send({t,request,...point,path,handle,move});
});
const BTN={0:"left",1:"middle",2:"right"};
cv.addEventListener("mousedown",(e)=>{ e.preventDefault(); cv.focus(); const p=pos(e);
  send({t:"mouse",action:"down",x:p.x,y:p.y,button:BTN[e.button]||"left",clickCount:e.detail||1,buttons:e.buttons,...mods(e)}); });
window.addEventListener("mouseup",(e)=>{ const p=pos(e);
  send({t:"mouse",action:"up",x:p.x,y:p.y,button:BTN[e.button]||"left",clickCount:1,buttons:e.buttons,...mods(e)}); });
let moveQueued=false,lastMove=null;
cv.addEventListener("mousemove",(e)=>{ lastMove=e; if(moveQueued)return; moveQueued=true;
  requestAnimationFrame(()=>{ moveQueued=false; if(!lastMove)return; const p=pos(lastMove);
    send({t:"mouse",action:"move",x:p.x,y:p.y,buttons:lastMove.buttons,...mods(lastMove)}); }); });
cv.addEventListener("contextmenu",(e)=>e.preventDefault());
cv.addEventListener("wheel",(e)=>{ e.preventDefault(); const p=pos(e);
  send({t:"wheel",x:p.x,y:p.y,dx:e.deltaX,dy:e.deltaY,...mods(e)});
  if(EMBED) pickReply({t:"moved"}); },{passive:false});
function printable(e){ return e.key && e.key.length===1 && !e.ctrlKey && !e.metaKey; }
// The focused stream lives in a separate document. Let the Preview host end Pick
// on Escape while preserving the canvas's normal keyboard forwarding.
if(EMBED) window.addEventListener("keydown",(e)=>{
  if(e.key==="Escape") parent.postMessage({type:"protoagent:keydown",combo:"escape"},"*");
});
cv.addEventListener("keydown",(e)=>{ e.preventDefault();
  send({t:"key",action:"down",key:e.key,code:e.code,keyCode:e.keyCode,text:printable(e)?e.key:"",...mods(e)}); });
cv.addEventListener("keyup",(e)=>{ e.preventDefault();
  send({t:"key",action:"up",key:e.key,code:e.code,keyCode:e.keyCode,...mods(e)}); });

// ── keep the browser viewport matched to the panel (full stretch + responsive) ──
// The server resizes Chrome's layout viewport to these dims (CDP), so the page reflows
// to fill the dock and frames come at its shape/DPI — no letterboxed "standard viewport".
let rzTimer=null;
function panelSize(){ const r=cv.parentElement.getBoundingClientRect();
  return { w:Math.round(r.width), h:Math.round(r.height), dpr:Math.min(window.devicePixelRatio||1, 2) }; }
function sendResize(){ const s=panelSize(); if(s.w>10 && s.h>10) send({t:"resize",w:s.w,h:s.h,dpr:s.dpr}); }
new ResizeObserver(()=>{ clearTimeout(rzTimer); rzTimer=setTimeout(sendResize, 220); }).observe(cv.parentElement);

// When the panel becomes visible/focused again, the console may have throttled it while
// hidden — reconnect if the socket dropped, else force a fresh frame so it snaps to current.
function onVisible(){ if(document.hidden) return; if(!connected) connect(); else { send({t:"refresh"}); sendResize(); } }
document.addEventListener("visibilitychange", onVisible);
window.addEventListener("focus", onVisible);

// ── boot ONCE — on the handshake (so apiFetch has the bearer for the gated ticket)
// or an 800ms fallback for a standalone/older host that posts no init. ──────────
let booted=false;
function boot(){ if(booted)return; booted=true; connect(); }
setStatus("", "connecting…");
kit.initPluginView(boot);
setTimeout(boot, 800);
</script></body></html>"""
