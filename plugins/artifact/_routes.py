"""The two routers: public PAGE (/plugins/artifact) + gated DATA (/api/plugins/artifact)."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from . import _config, _links, _media, _render_status, _shell, _store

log = logging.getLogger("protoagent.plugins.artifact")

_BLOB_CHUNK = 64 * 1024  # bytes per body message when streaming a blob download
_BLOB_RESOLVE_TRIES = 5  # store re-reads when the blob a read named was swept before it could be opened
_LINK_DIGEST_LIMIT = 128
_link_digests: OrderedDict[tuple, str] = OrderedDict()
_link_digest_lock = threading.Lock()


def _link_stamp(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _linked_digest(fh, st):
    """Reuse hashes only for unchanged POSIX file identities, never as fence authorization.

    ctime catches writes even when mtime is restored. Windows ctime may mean creation
    time, so it must hash each request. Keep only bounded metadata, never open handles.
    The lock coalesces concurrent Range requests while the first worker verifies a file.
    """
    from fastapi import HTTPException

    stamp = _link_stamp(st)
    cacheable = os.name == "posix" and st.st_ino != 0
    with _link_digest_lock:
        # A worker may have waited behind another verification; don't trust its
        # pre-wait stamp to select a cached digest after the file has changed.
        if _link_stamp(os.fstat(fh.fileno())) != stamp:
            raise HTTPException(409, {"state": "changed_or_missing"})
        if cacheable and stamp in _link_digests:
            _link_digests.move_to_end(stamp)
            return _link_digests[stamp]
        digest = _sha256_fd(fh)
        if _link_stamp(os.fstat(fh.fileno())) != stamp:
            raise HTTPException(409, {"state": "changed_or_missing"})
        if cacheable:
            _link_digests[stamp] = digest
            if len(_link_digests) > _LINK_DIGEST_LIMIT:
                _link_digests.popitem(last=False)
        return digest


def _open_blob(art_id: str, version: int):
    """Resolve a `file` artifact version to its sidecar blob and OPEN it: ``(file, meta, name)``.

    The blob is opened HERE, before any byte is sent, and the download streams from that handle
    (``_open_file_response``) — never re-opened by path at send time. The store is read without
    the lock, so another process's eviction can orphan and sweep this blob at any moment. Once
    it's open, that can't break the download: on POSIX the handle keeps reading the unlinked file;
    on Windows the sweep's delete is refused while the handle is open, and it retries on its next
    run (``_store._gc_blobs``). Serving by path instead — a check, then an open at send time —
    let a sweep in between fail the download after its headers had gone out.

    A blob swept between the store read and the open is not an error by itself: the store is
    read again, so "latest" follows a newer version that replaced it; a blob the store STILL
    names but that isn't on disk is a 404, as is a version that's gone."""
    from fastapi import HTTPException

    missing: set[str] = set()
    for _ in range(_BLOB_RESOLVE_TRIES):
        store = _store._read_store()
        art = _store._find(store, art_id)
        if art is None:
            raise HTTPException(404, f"unknown artifact {art_id}")
        vers = art.get("versions") or []
        if not vers:
            raise HTTPException(404, "no versions")
        if version:  # an EXPLICIT version must be in range — don't silently fall back to latest
            if not (1 <= version <= len(vers)):
                raise HTTPException(404, f"no version {version} (have 1..{len(vers)})")
            idx = version - 1
        else:  # 0/absent → latest
            idx = len(vers) - 1
        v = vers[idx]
        blob_name, meta = v.get("blob"), v.get("file") or {}
        if link := v.get("link"):  # a LINKED version (#4370): re-resolved by path, never a stored blob
            return _open_linked(link, meta)  # 403/409 on its own terms — no blob retry applies
        if not blob_name:
            raise HTTPException(404, "not a file artifact / no stored blob")
        if blob_name in missing:  # the store still names it, and it isn't on disk
            break
        f = _store._blob_path(art_id, blob_name)
        try:
            return _store._retry_denied(lambda: open(f, "rb")), meta, f.name  # closed by the response
        except FileNotFoundError:
            missing.add(blob_name)
    raise HTTPException(404, "blob missing")


def _sha256_fd(fh) -> str:
    """The SHA-256 of the file behind ``fh``, read whole from its CURRENT position in
    blob-sized chunks (the caller seeks back afterwards)."""
    h = hashlib.sha256()
    while True:
        chunk = fh.read(_BLOB_CHUNK)
        if not chunk:
            return h.hexdigest()
        h.update(chunk)


def _open_linked(link: dict, meta: dict):
    """A LINKED version's own serve path (ADR 0092 D2 / #4370): ``(fh, meta, name)`` like
    ``_open_blob`` so the blob route streams it with the same ``_open_file_response`` (Range/206
    intact), using the stored ``file`` meta for mime + filename.

    Unlike a stored blob — opened by fd and never re-resolved — a link is RE-RESOLVED by path
    through the LIVE fs fence (``_links._registry`` → ``registry.resolve``) on EVERY request, and
    NEVER from a stored absolute path. The fence is therefore the live authority: unregistering
    the project, or turning the filesystem off, REVOKES access. 403 ``linked file no longer
    reachable`` when the project is unknown/unregistered, fs is disabled, or the stored path now
    escapes the project (a symlink out of it — ``resolve`` follows it and refuses).

    TOCTOU is closed by opening the fd FIRST and verifying THAT fd: fstat it (size + mtime_ns),
    then verify its sha256 (cached by identity + change stamps) and seek back to 0.
    A gone file, or any size/mtime/digest mismatch, is 409
    ``{"state": "changed_or_missing"}`` with the fd closed and NO bytes sent — substituted bytes
    are never streamed."""
    from fastapi import HTTPException

    registry = _links._registry()
    if registry is None:  # no fs toolset on this host at all
        raise HTTPException(403, "linked file no longer reachable")
    try:
        target = registry.resolve(link.get("project") or "", link.get("path") or "")
    except ValueError:  # unknown/unregistered project, fs disabled (empty registry), or escapes the fence
        raise HTTPException(403, "linked file no longer reachable") from None
    try:
        fh = open(target, "rb")  # OPEN FIRST, then stat/digest this fd — no check-then-open window
    except OSError:
        raise HTTPException(409, {"state": "changed_or_missing"}) from None
    name = meta.get("filename") or os.path.basename(link.get("path") or "") or target.name
    ok = False
    try:
        st = os.fstat(fh.fileno())
        if st.st_size != link.get("size") or st.st_mtime_ns != link.get("mtime_ns"):
            raise HTTPException(409, {"state": "changed_or_missing"})
        if _linked_digest(fh, st) != link.get("sha256"):
            raise HTTPException(409, {"state": "changed_or_missing"})
        fh.seek(0)
        ok = True
    finally:
        if not ok:
            fh.close()
    return fh, meta, name


def _attachment(filename: str, disposition: str = "attachment") -> str:
    """A download's Content-Disposition, built the way Starlette's FileResponse builds it."""
    quoted = quote(filename)
    if quoted != filename:
        return f"{disposition}; filename*=utf-8''{quoted}"
    return f'{disposition}; filename="{filename}"'


@functools.cache
def _open_file_response():
    """The Response class that streams an ALREADY-OPEN file (built lazily, like the routers, so
    importing the plugin doesn't import Starlette)."""
    import anyio
    from starlette.responses import Response

    class OpenFileResponse(Response):
        """Stream ``fh`` from where it is, then close it — however the send ends (a completed
        download, a client that disconnected, an error), so a Windows handle never outlives
        the send and keeps blocking the blob sweep.

        Honours one HTTP ``Range`` (#4257): a ``bytes=`` range is a 206 with ``Content-Range``
        streaming just that slice (a <video> seeks without downloading the whole file), an
        unsatisfiable one a 416, and a multi-range or no header the whole body as a 200. Every
        response advertises ``Accept-Ranges: bytes``."""

        def __init__(
            self,
            fh,
            media_type: str,
            filename: str,
            range_header: str | None = None,
            disposition: str = "attachment",
            headers: dict | None = None,
        ) -> None:
            self.fh = fh
            size = os.fstat(fh.fileno()).st_size
            self.media_type = media_type
            self.background = None
            hdrs = {"accept-ranges": "bytes", "content-disposition": _attachment(filename, disposition)}
            hdrs.update({k.lower(): v for k, v in (headers or {}).items()})
            rng = _media.parse_range(range_header, size)
            self.start = 0
            if rng is False:
                self.status_code = 416
                self.size = 0
                hdrs["content-range"] = f"bytes */{size}"
            elif rng is None:
                self.status_code = 200
                self.size = size
            else:
                self.status_code = 206
                self.start, end = rng
                self.size = end - self.start + 1
                hdrs["content-range"] = f"bytes {self.start}-{end}/{size}"
            hdrs["content-length"] = str(self.size)
            self.init_headers(hdrs)

        async def __call__(self, scope, receive, send) -> None:
            try:
                await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
                if scope.get("method", "").upper() == "HEAD" or self.status_code == 416:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                if self.start:
                    await anyio.to_thread.run_sync(self.fh.seek, self.start)
                left = self.size
                while True:
                    chunk = await anyio.to_thread.run_sync(self.fh.read, min(_BLOB_CHUNK, left)) if left else b""
                    left -= len(chunk)
                    more = bool(chunk) and left > 0
                    await send({"type": "http.response.body", "body": chunk, "more_body": more})
                    if not more:
                        return
            finally:
                self.fh.close()

    return OpenFileResponse

_VENDOR_FILES = {
    # UMD (SRI-pinned in the shell's LIB map)
    "mermaid.min.js",
    "react.production.min.js",
    "react-dom.production.min.js",
    "babel.min.js",
    "pptx-renderer.min.js",  # @aiden0z/pptx-renderer as an IIFE (window.PptxRenderer) — slide previews
    "vega.min.js",  # vega / vega-lite / vega-embed UMD builds — `vega-lite` chart artifacts (ADR 0116)
    "vega-lite.min.js",
    "vega-embed.min.js",
    "jszip.min.js",  # JSZip + docx-preview UMD builds — .docx page previews
    "docx-preview.min.js",
    # ESM modules (SRI-pinned too): pdf.js, legacy build — PDF page previews. The lib loads by
    # <script type="module">; the shell fetches the worker module against its SRI hash and the
    # frame runs it as a blob: Worker (or, if that fails, as a module script on its main thread).
    "pdfjs.min.mjs",
    "pdfjs-worker.min.mjs",
    # ESM modules (the `react` import map): curated libs …
    "d3.mjs",
    "chartjs.mjs",
    "lucide.mjs",
    "marked.mjs",
    "three.module.min.js",  # three.js r170 self-contained ESM build — 3D `html`/`react` artifacts
    "anime.esm.min.js",  # anime.js 4.5.0 self-contained ESM build — animation for `html`/`react` artifacts
    # … React shims + authored design-system wrappers
    "react.shim.mjs",
    "react-dom-client.shim.mjs",
    "pl-ui.mjs",
    # The DS Vega chart theme (@protolabsai/design /vega — buildVegaConfig / vegaTooltipTheme),
    # loaded same-origin by the SHELL itself (not a frame), then injected into the chart frame as
    # source. Not SRI-pinned in the LIB map: the shell load is same-origin, not an opaque-sandbox
    # subresource. Verbatim-vendored; tests/test_artifact_vega.py guards it against DS drift.
    "pl-design-vega.mjs",
    # The DS embed theme-handoff module (@protolabsai/design /embed — themeTokenSnapshot /
    # snapshotToCss). Verbatim-vendored like pl-design-vega.mjs; same entry shape, same header.
    # embed.js is NOT self-contained — it does `import … from "./tokens.js"`, so tokens.js is
    # vendored beside it and MUST stay allowlisted too: the /vendor/{name} route is flat, and the
    # browser resolves that relative import against this module. tests/test_artifact_plugin.py
    # guards the closure and the DS drift.
    "pl-design-embed.mjs",
    "video-motion.js",  # tokens.js relative dependency — must resolve same-origin
    "tokens.js",  # the embed module's relative dependency (./tokens.js) — must resolve same-origin
    # The DS element-default stylesheet (@protolabsai/ui-css /styles/embed.css). FRAME-ONLY
    # :where() zero-specificity defaults, embedded in the sandboxed frame beside the embed
    # module's token snapshot — NEVER imported under apps/web. Served as text/css (below), not
    # JavaScript. Verbatim-vendored; tests/test_artifact_plugin.py guards the DS drift.
    "pl-embed.css",
}


def _is_int(x) -> bool:
    """A JSON integer — not a bool (``True`` is an ``int`` in Python) and not a float."""
    return isinstance(x, int) and not isinstance(x, bool)


def _open_version(art_id: str, version: int) -> tuple[int, dict]:
    from fastapi import HTTPException

    art = _store._find(_store._read_store(), art_id)
    if art is None:
        raise HTTPException(404, f"unknown artifact {art_id}")
    versions = art.get("versions") or []
    n = version or len(versions)
    if not 1 <= n <= len(versions):
        raise HTTPException(404, f"no version {version}")
    v = versions[n - 1]
    if not v.get("blob") and not v.get("link"):
        raise HTTPException(404, "not a file artifact")
    return n, v


def _open_ticket_subject(art_id: str, version: int, value: dict) -> str:
    # Domain separation from core media signatures. Bind the grant to the BYTES this version
    # serves — never the whole version record. A stored version also carries a MUTABLE `render`
    # verdict that POST /render-status stamps (with a fresh ts) after the console previews it,
    # which markdown/file previews do; signing the whole dict would 404 the still-valid link the
    # moment a verdict lands, though the file is unchanged. The sidecar `blob` token (random and
    # unique per save) and the `link` reference (project/path + size/mtime/sha256) are exactly
    # what pick the bytes: a version-cap trim that shifts this position onto another version, or a
    # replaced linked file, changes one of them and the grant stops verifying — a render stamp
    # changes neither. ``_open_version`` has already guaranteed one of the two is present.
    identity = {k: value[k] for k in ("blob", "link") if k in value}
    return "artifact-open:" + json.dumps([art_id, version, identity], sort_keys=True, separators=(",", ":"))


def _open_artifact_path(art_id: str, version: int, ttl_s: int = _media.TTL_S) -> str:
    # Core media signing is shared across the server and operator-MCP processes; the
    # inline preview ticket table is process-local and cannot serve tool-issued grants.
    from infra.media import sign_name

    n, value = _open_version(art_id, version)
    fh, _, _ = _open_blob(art_id, n)
    fh.close()
    exp = int(time.time()) + ttl_s
    ticket = sign_name(_open_ticket_subject(art_id, n, value), exp)
    return f"/plugins/artifact/media/artifact/{quote(art_id, safe='')}/blob?version={n}&exp={exp}&t={ticket}"


# ── standalone page for a RENDERED artifact (html/react/markdown/mermaid/svg/vega-lite) ──────────
# The file-artifact open link above serves stored BYTES; a rendered kind has none to serve — it
# only exists once the shell builds its sandboxed frame. So its open link is a PAGE: the shell
# itself, in a `standalone` mode that renders the one version embedded in the page (no console
# handshake, no bearer, no store poll), through the SAME srcdoc() builder the panel uses — so the
# nested sandbox, its per-kind CSP, the vendored SRI libs and the DS kit injection are unchanged.
# The grant is the same expiring core media signature as the blob link, domain-separated.
_PAGE_THEMES = frozenset({"light", "dark"})
# The page itself is the shell's chrome: same-origin, never sniffed, never cached (it embeds the
# version's source), never framed (a hostile page can't wrap a leaked link), and it never sends
# the ticket URL on as a Referer. No document CSP on purpose: a srcdoc frame INHERITS its
# parent's policy, so one here would also constrain every artifact frame the shell builds — the
# frames carry their own per-kind CSP and sandbox instead, exactly as in the panel (/view).
PAGE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def _page_version(art_id: str, version: int) -> tuple[int, dict, dict]:
    """``(n, art, version record)`` for a RENDERED artifact version; 404 for unknown/out-of-range,
    and for a ``file`` artifact (it opens through the blob link, never as a page)."""
    from fastapi import HTTPException

    from ._ref import _KINDS

    art = _store._find(_store._read_store(), art_id)
    if art is None:
        raise HTTPException(404, f"unknown artifact {art_id}")
    versions = art.get("versions") or []
    n = version or len(versions)
    if not 1 <= n <= len(versions):
        raise HTTPException(404, f"no version {version}")
    if _store._is_file(art) or art.get("kind") not in _KINDS - {"file"}:
        raise HTTPException(404, "not a rendered artifact")
    return n, art, versions[n - 1]


def _page_ticket_subject(art_id: str, version: int, kind: str, value: dict) -> str:
    # Its own domain ("artifact-page:"), so a page grant never verifies as a blob grant or a core
    # media link, or the reverse. Bound to what the page RENDERS — kind + the version's source
    # (sha256) + its commit ts — never the whole record: the mutable `render` verdict the console
    # stamps after a preview must not 404 a still-valid link. A version-cap trim that shifts a
    # different version onto this position changes the source/ts, so the old grant stops verifying.
    digest = hashlib.sha256(str(value.get("code") or "").encode("utf-8")).hexdigest()
    return "artifact-page:" + json.dumps([art_id, version, kind, value.get("ts"), digest], separators=(",", ":"))


def _open_page_grant(art_id: str, version: int, ttl_s: int = _media.TTL_S) -> tuple[int, int, str]:
    """``(version, exp, path)``: the signed standalone-page path for a rendered artifact version
    (0 = latest, resolved NOW so a later edit doesn't swap what the link shows). Expires after
    ``ttl_s`` (default ``_media.TTL_S``) like the file open link."""
    from infra.media import sign_name

    n, art, value = _page_version(art_id, version)
    exp = int(time.time()) + ttl_s
    ticket = sign_name(_page_ticket_subject(art_id, n, art["kind"], value), exp)
    return n, exp, f"/plugins/artifact/media/artifact/{quote(art_id, safe='')}/page?version={n}&exp={exp}&t={ticket}"


def _open_page_path(art_id: str, version: int, ttl_s: int = _media.TTL_S) -> str:
    """The signed standalone-page path alone (what ``open_artifact`` hands out)."""
    return _open_page_grant(art_id, version, ttl_s=ttl_s)[2]


def _script_json(payload: dict) -> str:
    """``payload`` as JSON that is inert inside an HTML ``<script type="application/json">``: every
    ``<``, ``>`` and ``&`` is a JSON escape, so artifact source containing ``</script>`` or
    ``<!--`` can never close the element or start markup in the SHELL page (same-origin — that
    would be script on the agent's origin). JSON.parse turns the escapes back into the source."""
    out = json.dumps(payload, ensure_ascii=False)
    for ch, rep in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), (" ", "\\u2028"), (" ", "\\u2029")):
        out = out.replace(ch, rep)
    return out


def _page_html(art: dict, n: int, value: dict, theme: str) -> str:
    """The shell page in standalone mode with one version embedded. ``theme`` (``light``/``dark``)
    forces the DS kit's palette via ``data-theme``; anything else leaves it off, so the kit follows
    ``prefers-color-scheme``."""
    from html import escape

    total = int(_store._version_key(art)[0])
    vers = art.get("versions") or []
    payload = {
        "id": art["id"],
        "kind": art["kind"],
        "title": art.get("title") or "",
        "code": str(value.get("code") or ""),
        "version": n,
        "n": total - len(vers) + n,  # the LIFETIME number the agent reported (#3617)
        "ts": value.get("ts"),
    }
    title = escape(payload["title"] or f"{art['kind']} artifact")
    attrs = ' class="standalone"' + (f' data-theme="{theme}"' if theme in _PAGE_THEMES else "")
    # tests/test_artifact_page.py pins the three anchors these replace, so a shell.html edit
    # that moves one fails there instead of silently serving the panel.
    page = _shell._SHELL_HTML.replace("<html>", f"<html{attrs}>", 1)
    page = page.replace(
        '<meta charset="utf-8">',
        f'<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title>"
        f'<script type="application/json" id="__artpage">{_script_json(payload)}</script>',
        1,
    )
    # The module loads beside the page in the panel (/plugins/artifact/view → shell.js); this page
    # sits three segments deeper (/plugins/artifact/media/artifact/<id>/page). Relative, so it
    # stays slug-aware under the fleet proxy.
    page = page.replace('<script type="module" src="shell.js">', '<script type="module" src="../../../shell.js">', 1)
    return page


def _build_view_router():
    """The shell PAGE — served under the PUBLIC ``/plugins/artifact`` prefix
    (plugin-view rule 2): a browser iframe page-load can't carry an Authorization
    bearer, so a gated page 401-blanks under the token gate. The page is also where
    the slug-aware base is derived (``location.pathname.split("/plugins/")[0]``), so
    it MUST live under ``/plugins/`` — a ``/api/plugins/`` page poisons the base to
    ``/api`` and the kit's ``/_ds/`` assets 404 (the bug this split fixes). The page
    fetches its DATA from the gated data router with the handshake token."""
    from fastapi import APIRouter, Header, HTTPException
    from fastapi.responses import FileResponse, HTMLResponse, Response

    router = APIRouter()
    _media.install_log_redaction()  # the media ticket rides the query; keep it out of access logs

    @router.get("/view")
    async def _view():
        return HTMLResponse(_shell._SHELL_HTML)

    # Inline media (#4257): a file artifact's image/video bytes for the panel's <img>/<video>,
    # which can't carry the bearer. PUBLIC prefix, so it gates ITSELF on a ticket minted by the
    # gated ``POST /api/plugins/artifact/artifact/{id}/media-ticket`` and bound to this exact
    # version. Range-aware (seek without downloading the whole file); only allowlisted image/
    # video types, under nosniff + a sandboxing CSP (_media.SAFE_HEADERS). Unknown/expired
    # tickets and non-media files are the same 404 — the route reveals nothing without a ticket.
    @router.api_route("/media/{art_id}", methods=["GET", "HEAD"], include_in_schema=False)
    async def _media_route(art_id: str, version: int = 0, t: str = "", req_range: str | None = Header(None, alias="range")):
        granted = _media.check(t, art_id, version) if version >= 1 else None
        if granted is None:
            return Response(status_code=404)
        try:
            fh, meta, name = _open_blob(art_id, version)
        except HTTPException:
            return Response(status_code=404)
        mt = _media.media_type(meta)
        # The version at this index must still hold the MINTED blob: a version-cap trim shifts
        # indices, and a ticket for v1 must never start serving what is now v1 (an older v2).
        if mt is None or name != granted:
            fh.close()
            return Response(status_code=404)
        return _open_file_response()(
            fh, mt, meta.get("filename") or name, range_header=req_range, disposition="inline", headers=_media.SAFE_HEADERS
        )

    @router.api_route("/media/artifact/{art_id}/blob", methods=["GET", "HEAD"], include_in_schema=False)
    def _open_download(
        art_id: str, version: int = 0, exp: str = "", t: str = "",
        req_range: str | None = Header(None, alias="range"),
    ):
        from infra.media import verify_name

        if len(t) != 64 or any(c not in "0123456789abcdef" for c in t):
            return Response(status_code=404)
        if version < 1 or not exp.isascii() or not exp.isdigit() or len(exp) > 12 or int(exp) <= time.time():
            return Response(status_code=404)
        try:
            n, value = _open_version(art_id, version)
            if not verify_name(_open_ticket_subject(art_id, n, value), t, exp):
                return Response(status_code=404)
            if value.get("link"):
                fh, meta, name = _open_linked(value["link"], value.get("file") or {})
            else:
                fh, meta, name = _open_blob(art_id, n)
                if name != _store._blob_path(art_id, value["blob"]).name:
                    fh.close()
                    return Response(status_code=404)
        except HTTPException:
            return Response(status_code=404)
        return _open_file_response()(
            fh, meta.get("mime") or "application/octet-stream", meta.get("filename") or name,
            range_header=req_range, disposition="inline", headers=_media.SAFE_HEADERS,
        )

    # Standalone page for a RENDERED artifact version — the browser link open_artifact hands out
    # for html/react/markdown/mermaid/svg/vega-lite. PUBLIC prefix (a new tab carries no bearer)
    # under /media/ so core's access-log redactor scrubs the `t=` ticket; it SELF-GATES exactly
    # like the blob link above: a malformed, expired, forged or other-version ticket, a missing
    # one, an unknown id, or a file artifact are all the same bare 404. `theme` is presentation
    # only (not signed). The generated code runs in the shell's nested sandbox, unchanged.
    @router.get("/media/artifact/{art_id}/page", include_in_schema=False)
    def _open_page(art_id: str, version: int = 0, exp: str = "", t: str = "", theme: str = ""):
        from infra.media import verify_name

        if len(t) != 64 or any(c not in "0123456789abcdef" for c in t):
            return Response(status_code=404)
        if version < 1 or not exp.isascii() or not exp.isdigit() or len(exp) > 12 or int(exp) <= time.time():
            return Response(status_code=404)
        try:
            n, art, value = _page_version(art_id, version)
        except HTTPException:
            return Response(status_code=404)
        if not verify_name(_page_ticket_subject(art_id, n, art["kind"], value), t, exp):
            return Response(status_code=404)
        return HTMLResponse(_page_html(art, n, value, theme), headers=PAGE_HEADERS)

    # The shell's module script, same-origin beside the page (its relative ``src``
    # resolves against /plugins/artifact/view). NOT immutable-cached like vendor
    # files — it changes with the plugin, so a stale cache would desync it from
    # the page and the data plane.
    @router.get("/shell.js")
    async def _shell_js():
        return Response(
            content=_shell._SHELL_JS,
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    # Vendored JS libs (react/react-dom/babel/mermaid) served SAME-ORIGIN so the
    # react/mermaid kinds work fully OFFLINE — no cdnjs dependency, and the
    # `network: []` capability is now literally true. Allowlisted (no path
    # traversal); the sandboxed artifact iframe loads these by absolute URL.
    # Versioned bytes → cache hard; SRI in the artifact still pins them.
    @router.get("/vendor/{name}")
    async def _vendor(name: str):
        if name not in _VENDOR_FILES:
            return Response(status_code=404)
        f = Path(__file__).parent / "vendor" / name
        if not f.exists():
            return Response(status_code=404, content=f"{name} not vendored")
        # Media type follows the extension: a .css default sheet (pl-embed.css) must be served
        # as text/css so the frame can apply it as a stylesheet; everything else is a JS/ESM lib.
        media_type = "text/css" if name.endswith(".css") else "application/javascript"
        return FileResponse(
            f,
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                # The sandboxed artifact iframe is an opaque origin, so its load of
                # this lib is cross-origin → CORS + crossorigin="anonymous" are
                # needed for the SRI check to run.
                "Access-Control-Allow-Origin": "*",
            },
        )

    return router


# Max ids one /refs call resolves — a long transcript's chips each ask for their own id, so
# this only bounds a hand-crafted request.
_REFS_MAX = 50


def _build_data_router():
    """The DATA routes — mounted under ``/api/plugins/artifact`` so they inherit the
    operator bearer gate (plugin-view rule 2). The shell page reads them with the
    handshake token; DELETE is the panel's user-driven cleanup."""
    from fastapi import APIRouter, Body, Header, HTTPException, Response
    from fastapi.responses import JSONResponse

    router = APIRouter()

    def _busy_503(fn):
        """A store that stays locked past its bound (``_store.StoreLockTimeout``, raised before the
        route changed anything) is a 503 with Retry-After, not a 500 — a wedged holder elsewhere."""

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except _store.StoreLockTimeout as e:
                raise HTTPException(503, str(e), headers={"Retry-After": "5"}) from None

        return wrapper

    @router.get("/current")
    async def _current_artifact() -> dict:
        """The focused artifact's latest version (back-compat shape + version info)."""
        _render_status._note_poll()  # a poll ⇒ a renderer is live (gates the inline render-error wait, #1458)
        store = _store._read_store()
        art = _store._find(store, store["current"])
        if art is None:
            return {
                "id": "",
                "kind": "",
                "code": "",
                "title": "",
                "ts": 0,
                "version": 0,
            }
        v = art["versions"][-1]
        return {
            "id": art["id"],
            "kind": art["kind"],
            "code": v["code"],
            "title": art["title"],
            "ts": v["ts"],
            "version": len(art["versions"]),
        }

    @router.get("/history")
    async def _history(if_none_match: str | None = Header(default=None)):
        """The full store — every artifact with its version chain — for the panel's
        artifact picker + version navigation.

        Conditional (#2256): responses carry a weak ETag derived from the store
        file's mtime+size, and a matching ``If-None-Match`` short-circuits to an
        empty 304 BEFORE the store is even read — the panel polls continuously,
        and between changes that poll must cost nothing to serve."""
        _render_status._note_poll()  # a poll ⇒ a renderer is live (gates the inline render-error wait, #1458)
        etag = _store._store_etag()
        if etag and if_none_match == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return JSONResponse(_store._read_store(), headers={"ETag": etag})

    @router.get("/refs")
    async def _refs(ids: str = "") -> dict:
        """Metadata for the console's ``artifact-ref`` chips (#3617): for each requested id
        still in the store, its title, kind, lifetime ``version_count`` and the lifetime
        number of its OLDEST kept version (``oldest`` — anything below it was trimmed at the
        ``max_versions`` cap). An evicted/deleted id is simply absent. No code: a chip needs
        "does v2 still exist, and how many are there now", never the source.

        Deliberately NOT a renderer poll (no ``_note_poll``): a chip in the transcript is not a
        live panel, so it must not make create/edit wait on a render verdict nothing will send."""
        wanted = [i for i in dict.fromkeys(x.strip() for x in (ids or "").split(",")) if i][:_REFS_MAX]
        out: dict = {}
        if wanted:
            store = _store._read_store()
            for art_id in wanted:
                art = _store._find(store, art_id)
                if art is None:
                    continue
                total = int(_store._version_key(art)[0])
                out[art_id] = {
                    "title": art.get("title") or "",
                    "kind": art.get("kind") or "",
                    "version_count": total,
                    "oldest": total - len(art.get("versions") or []) + 1,
                }
        return {"artifacts": out}

    @router.post("/render-status")
    @_busy_503
    @_store.serialized
    def _render_status_route(body: dict = Body(...)) -> dict:
        # Named *_route: a bare `_render_status` here would shadow the module import
        # for every sibling closure in this builder (the #2817 split's one collision).
        """The sandbox's render verdict for a version, relayed by the shell (#1458): the
        nested artifact frame reports ``{ok}`` once it mounts or ``{ok:false, error}`` when
        it throws / never mounts. Stamped onto the version so check_artifact + the create/edit
        tools can surface render failures back to the agent. Best-effort: unknown id/version
        is a no-op (the panel may be a version behind), never an error.

        ``version`` is the position the panel rendered — and at the max_versions cap a commit
        between the render and this POST trims the front and shifts every version down a slot,
        so position N then holds the NEXT edit, which would be stamped with this verdict. So the
        shell also sends the rendered version's identity: ``n``, its lifetime number, and its
        ``ts`` — exactly the key ``_store._locate_version`` resolves, trim or no trim (``ts``
        alone can't: two commits in one millisecond share it). The verdict lands on that version,
        or is dropped if it's gone. Older cached shells degrade: ``ts`` without ``n`` matches by
        ts (a same-millisecond pair can still be confused there), and a bare position stamps by
        position as it always did."""
        art_id = str(body.get("id") or "")
        try:
            version = int(body.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        store = _store._read_store()
        art = _store._find(store, art_id)
        vers = (art or {}).get("versions") or []
        idx = version - 1 if 1 <= version <= len(vers) else None
        ts, n = body.get("ts"), body.get("n")
        if _is_int(ts) and _is_int(n):  # the current shell: resolve by identity, never by position
            pos = _store._locate_version(art, (n, ts)) if art else None
            idx = pos - 1 if pos else None
        elif _is_int(ts) and (idx is None or vers[idx].get("ts") != ts):  # an older shell: ts only
            hits = [i for i, v in enumerate(vers) if v.get("ts") == ts]
            idx = hits[0] if len(hits) == 1 else None
        if idx is None:
            return {"ok": True, "recorded": False}
        art["versions"][idx]["render"] = {
            "ok": bool(body.get("ok")),
            "error": str(body.get("error") or "")[: _render_status._RENDER_ERR_MAX],
            "ts": _store._now(),
        }
        _store._write_store(store)
        return {"ok": True, "recorded": True}

    @router.post("/ask")
    async def _ask(body: dict = Body(...)) -> dict:
        """Interactive bridge: a sandboxed artifact's ``window.protoArtifact.ask(prompt)``
        reaches the agent here (the ``window.claude.complete`` analog). OPT-IN
        (``ARTIFACT_ASK_ENABLED``) — letting artifact code trigger LLM calls is a
        cost/abuse surface. Gated by the operator bearer like the rest. Runs a BARE
        completion (no tools/agent loop) via the consumption SDK."""
        if not _config._ask_enabled():
            raise HTTPException(
                403,
                "Artifact 'ask' is disabled — set ARTIFACT_ASK_ENABLED=1 to let artifacts call the agent.",
            )
        prompt = str(body.get("prompt", "")).strip()
        if not prompt:
            raise HTTPException(400, "prompt required")
        cap = _config._ask_max_chars()
        if len(prompt) > cap:
            raise HTTPException(413, f"prompt too long (> {cap} chars)")
        try:
            from graph.sdk import complete  # ADR 0043 consumption SDK
        except Exception:  # noqa: BLE001
            raise HTTPException(
                501,
                "This protoAgent build doesn't support artifact ask (needs graph.sdk.complete — upgrade the host).",
            ) from None
        try:
            text = await complete(prompt, system=_config._ask_system())
        except Exception as e:  # noqa: BLE001
            log.warning("[artifact] ask completion failed", exc_info=True)
            raise HTTPException(502, f"completion failed: {e}") from None
        return {"text": text}

    @router.put("/artifact/{art_id}")
    @_busy_503
    @_store.serialized
    def _save_edit(art_id: str, body: dict = Body(...)) -> dict:
        """Save a USER edit (the panel's in-panel code editor) as a new version. Like the
        agent's rewrite, but tagged ``by: user`` so the provenance is visible — and, like
        every edit, it APPENDS a version rather than overwriting (no silent clobber)."""
        code = str(body.get("code", ""))
        if err := _store._too_big(code):
            raise HTTPException(413, err)
        store = _store._read_store()
        art = _store._find(store, art_id)
        if art is None:
            raise HTTPException(404, f"unknown artifact {art_id}")
        if _store._is_file(art):  # a file artifact's preview isn't user-editable (would orphan its blob)
            raise HTTPException(409, "file artifacts are not editable — re-save the file")
        # A panel edit is a small change to the same diagram: its code links carry over, like
        # update_artifact's (a key the edit removed simply stops matching anything).
        links = art["versions"][-1].get("links") or None
        v = _store._commit_version(store, art, code, by="user", extra={"links": dict(links)} if links else None)
        return {"ok": True, "id": art_id, "version": v}

    @router.get("/artifact/{art_id}/blob")
    async def _blob(art_id: str, version: int = 0, req_range: str | None = Header(None, alias="range")):
        """Serve a `file` artifact version's stored BYTES for download (ADR 0092 D2). The
        panel's Download button hits this with the operator bearer; ``version`` is 1-based
        (0/absent = latest). Returns the sidecar blob with its stored mime + an attachment
        filename. 404 if the artifact/version/blob is missing or isn't a file artifact.
        A ``Range`` header gets a 206 slice (``Accept-Ranges: bytes`` on every response).

        Streamed from a handle opened before the response starts (``_open_blob``), so an
        eviction in another process can't cut the download short once it's begun.

        A LINKED version (#4370) has no stored blob: its bytes are re-resolved by path through
        the live fs fence on this request (403 if the project is gone / fs is off / the path
        escapes it) and stamp-checked against the saved size+mtime+sha256 (409
        ``{"state": "changed_or_missing"}`` on any mismatch) before a single byte goes out."""
        from starlette.concurrency import run_in_threadpool

        # Includes whole-file verification on a linked cache miss. Do not block the
        # event loop; the worker is shielded from cancellation until it hands back the fd.
        fh, meta, name = await run_in_threadpool(_open_blob, art_id, version)
        return _open_file_response()(
            fh, meta.get("mime") or "application/octet-stream", meta.get("filename") or name, range_header=req_range
        )

    @router.get("/artifact/{art_id}/pdf-window")
    async def _pdf_window(art_id: str, version: int = 0, page: int = 1):
        """A WINDOW of pages from a windowed PDF version (#5999) — one over the whole-document
        preview limits, stamped ``pdf.window`` at save. The panel renders this small PDF instead
        of the whole file: ``page`` (1-based, clamped) and the pages around it, cut and re-checked
        by ``_pdfview.window``. Headers ``X-Pdf-First`` (the window's first page number) and
        ``X-Pdf-Total`` (the document's page count) place it. The bytes come through
        ``_open_blob``, so a LINKED version gets the same fence + stamp check as a download
        (403/409). 409 for a version that isn't windowed, 422 when no window passes the checks."""
        from starlette.concurrency import run_in_threadpool

        from . import _pdfview

        def cut() -> tuple[bytes, int, int]:
            fh, meta, _name = _open_blob(art_id, version)
            try:
                pdf = meta.get("pdf") or {}
                if pdf.get("render") is not True or pdf.get("window") is not True:
                    raise HTTPException(409, "this version isn't a windowed PDF — download it from the blob route")
                data = fh.read()
            finally:
                fh.close()
            try:
                return _pdfview.window(data, page)
            except _pdfview.WindowRefused as e:
                raise HTTPException(422, f"no page preview: {e}") from None

        out, first, total = await run_in_threadpool(cut)
        return Response(
            out,
            media_type="application/pdf",
            headers={"X-Pdf-First": str(first), "X-Pdf-Total": str(total), "Cache-Control": "no-store"},
        )

    @router.post("/artifact/{art_id}/media-ticket")
    async def _media_ticket(art_id: str, version: int = 0) -> dict:
        """Mint a short-lived ticket for the PUBLIC media route (#4257) — a <video>/<img> can't
        carry the bearer, so this gated call stands in for it. Bound to one explicit version
        (0/absent resolves to the latest NOW, so a later save doesn't swap what's playing).
        404 for an unknown artifact/version, 415 for a file that isn't inline image/video — or a
        LINKED version (#4370), which serves in place from its project, not via a media ticket."""
        store = _store._read_store()
        art = _store._find(store, art_id)
        if art is None:
            raise HTTPException(404, f"unknown artifact {art_id}")
        vers = art.get("versions") or []
        if version and not (1 <= version <= len(vers)):
            raise HTTPException(404, f"no version {version} (have 1..{len(vers)})")
        n = version or len(vers)
        if n and vers[n - 1].get("link"):  # a LINKED version serves in place, not via an inline ticket (#4370)
            raise HTTPException(415, "linked files are served in place, not through an inline media ticket")
        if not n or not vers[n - 1].get("blob"):
            raise HTTPException(404, "not a file artifact / no stored blob")
        if _media.media_kind(vers[n - 1].get("file") or {}) is None:
            raise HTTPException(415, "not an inline image/video file")
        tok = _media.mint(art_id, n, _store._blob_path(art_id, vers[n - 1]["blob"]).name)
        return {"ticket": tok, "version": n, "path": f"/plugins/artifact/media/{quote(art_id)}?version={n}&t={tok}"}

    @router.post("/artifact/{art_id}/page-link")
    def _page_link(art_id: str, version: int = 0) -> dict:
        """The signed standalone-page link for a RENDERED artifact version (#4939): the panel's
        "Open in browser" button. The same grant ``open_artifact`` hands out (``_open_page_grant``):
        bound to this version's kind + source + commit ts, expiring after ``_media.TTL_S``.
        ``version`` is 1-based, 0/absent = the latest NOW (a later save doesn't swap what the link
        shows). 404 for an unknown artifact/version or a ``file`` artifact (it opens through its
        blob link, and the panel's Download already serves it)."""
        n, exp, path = _open_page_grant(art_id, version)
        return {"path": path, "version": n, "exp": exp}

    @router.delete("/artifact/{art_id}")
    @_busy_503
    @_store.serialized
    def _delete(art_id: str) -> dict:
        """Delete an artifact (the panel's trash button). Gated like the rest."""
        store = _store._read_store()
        if _store._find(store, art_id) is None:
            raise HTTPException(404, f"unknown artifact {art_id}")
        store["artifacts"] = [a for a in store["artifacts"] if a["id"] != art_id]
        if store["current"] == art_id:
            store["current"] = store["artifacts"][0]["id"] if store["artifacts"] else None
        _store._write_store(store)
        _store._emit("deleted", {"id": art_id})
        return {"ok": True, "deleted": art_id}

    return router
