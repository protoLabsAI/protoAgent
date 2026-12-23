"""A small built-in static file server for Preview on a plain HTML folder (#workspace-preview).

When a project has an ``index.html`` and no usable ``dev`` script, Preview serves the folder
itself instead of running a dev server (``preview.STATIC``). The server is stdlib only and
deliberately narrow:

* **Loopback only.** It binds ``127.0.0.1`` on a free port, and answers only requests whose
  ``Host`` is that loopback address (a DNS-rebound name can't read the folder).
* **Only the project's own, non-secret files.** A request is refused — always ``404``, so
  a refusal doesn't reveal what exists — when its path has a ``..``/``.`` segment (plain or
  ``%2e``-encoded), a backslash, a NUL or a drive colon; when it resolves (symlinks
  followed) outside the root; when any segment of the requested or the resolved path is a
  dotfile or dot-directory (``.git``, ``.env``, …); or when ``tools.code_workspace.hidden``
  / ``tools.fs_secrets.is_secret_path`` calls it secret. No directory listings: a directory
  serves its ``index.html`` (which passes the same checks) or nothing.
* **Live reload.** A watcher polls the tree's file stamps. HTML responses carry a tiny script
  that listens on the server's own SSE endpoint with the change counter the page was served
  at, and reloads the page only when the counter moves past it — never at any other time.
* **Process shape.** :class:`StaticServer` quacks like the ``Popen`` a dev server is
  (``poll()``, ``pid``, no ``stdout``), so :class:`preview.DevServer` holds either;
  :meth:`StaticServer.stop` closes the listening socket and frees the port.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import stat
import threading
from collections import deque
from contextlib import nullcontext
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, unquote, urlsplit

log = logging.getLogger("protoagent.plugins.agent_browser")

HOST = "127.0.0.1"
EVENTS_PATH = "/__protoagent_preview/events"
_POLL_S = 0.5
_KEEPALIVE_S = 15.0
# Bounds on the watcher's walk: a huge tree stops being scanned past this many entries.
_MAX_WATCHED = 20000
_SKIP_WATCH = frozenset({"node_modules", "__pycache__"})

_RELOAD_SCRIPT = (
    '<script data-protoagent-preview-reload>(()=>{{const s=new EventSource('
    '"{path}?since={version}");s.addEventListener("reload",()=>{{s.close();location.reload()}})}})()'
    "</script>"
)


def _secret(rel: str) -> bool:
    """``rel`` (a root-relative POSIX path) is something the Code pane hides as secret."""
    try:
        from tools.code_workspace import hidden
    except ImportError:  # host-free: fall back to the secret-name list alone
        try:
            from tools.fs_secrets import is_secret_path
        except ImportError:
            return False
        return bool(is_secret_path(rel))
    return hidden(rel)


def _refused_segments(parts: list[str]) -> bool:
    for part in parts:
        if not part or part.startswith(".") or "\\" in part or "\0" in part or ":" in part:
            return True
    return False


class _Refused(ValueError):
    """A reason safe to log without including any request or filesystem data."""


def resolve_request(root: Path, raw_path: str) -> Path | None:
    """The regular file under ``root`` that ``raw_path`` (the request target's path) names,
    or None when the request must be refused. ``root`` must already be resolved."""
    try:
        return _resolve_file(root, raw_path)[0]
    except (_Refused, UnicodeDecodeError):
        return None


def _resolve_file(root: Path, raw_path: str) -> tuple[Path, bool]:
    """Resolve the file and remember whether a directory supplied its index."""
    path = unquote(raw_path, errors="strict") if raw_path else "/"
    if not path.startswith("/") or path.startswith("//"):
        raise _Refused("absolute or invalid request target")
    parts = [p for p in path.split("/") if p != ""]
    if _refused_segments(parts):
        raise _Refused("unsafe or hidden path segment")
    candidate = root.joinpath(*parts)
    for directory_index in (False, True):
        requested = candidate.relative_to(root)
        if requested.parts and _secret(requested.as_posix()):
            raise _Refused("secret-like path")
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            raise _Refused("missing or inaccessible file") from None
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            raise _Refused("target outside the project") from None
        if rel.parts and (_refused_segments(list(rel.parts)) or _secret(rel.as_posix())):
            raise _Refused("hidden or secret-like target")
        if resolved.is_dir() and not directory_index:
            candidate = candidate / "index.html"
            continue
        if resolved.is_file():
            return resolved, directory_index
        break
    raise _Refused("not a regular file")


def _open_file(target: Path) -> int:
    # Pin the parent like the Code pane does. O_NOFOLLOW alone only protects
    # the last component if a folder is replaced with a link after resolution.
    try:
        from tools.code_workspace import pinned_directory
    except ImportError:  # Same host-free fallback as the secret-name check.
        parent = nullcontext(None)
    else:
        parent = pinned_directory(target.parent)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with parent as fd:
        return os.open(target if fd is None else target.name, flags, dir_fd=fd)


class _Watcher:
    """Polls file stamps under the root and bumps :attr:`version` once per detected change."""

    def __init__(self, root: Path, poll_s: float):
        self.root = root
        self.poll_s = max(_POLL_S, poll_s)
        self.version = 0
        self.changed = threading.Condition()
        self.stopped = threading.Event()
        self._snapshot = self._timed_scan()
        self._thread = threading.Thread(target=self._run, name="preview-static-watch", daemon=True)
        self._thread.start()

    def _timed_scan(self) -> dict[str, tuple[int, int]]:
        # Include the initial scan and failed walks in the same ~5% duty cycle.
        started = monotonic()
        try:
            return self._scan()
        finally:
            self._delay = max(self.poll_s, 20 * (monotonic() - started))

    def _scan(self) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in _SKIP_WATCH]
            for name in filenames:
                if name.startswith("."):
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full, follow_symlinks=False)
                except OSError:
                    continue
                out[full] = (st.st_mtime_ns, st.st_size)
                if len(out) >= _MAX_WATCHED:
                    return out
        return out

    def _run(self) -> None:
        while not self.stopped.wait(self._delay):
            try:
                snap = self._timed_scan()
            except Exception:  # noqa: BLE001 — a vanished root must not kill the thread
                log.debug("[agent_browser] static preview scan failed", exc_info=True)
                continue
            if snap != self._snapshot:
                self._snapshot = snap
                with self.changed:
                    self.version += 1
                    self.changed.notify_all()

    def stop(self) -> None:
        self.stopped.set()
        with self.changed:
            self.changed.notify_all()
        self._thread.join(timeout=2)


class _Handler(BaseHTTPRequestHandler):
    server_version = "protoAgentPreview"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    server: _HTTPServer

    def log_message(self, format, *args):  # noqa: A002 — the stdlib's signature
        log.debug("[agent_browser] static preview: " + format, *args)

    def _not_found(self, reason: str) -> None:
        message = f"Static preview: 404 ({reason})"
        log.info("[agent_browser] %s", message)
        self.server.log.append(message)
        body = b"Not found\n"
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").strip().lower()
        return host in (f"{HOST}:{port}", f"localhost:{port}")

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        if self.server.watcher.stopped.is_set():
            self.close_connection = True
            return self._not_found("server stopped")
        if not self._host_ok():
            return self._not_found("invalid host")
        # BaseHTTPRequestHandler normalizes leading // before setting self.path.
        raw_target = self.requestline.split()[1]
        if not raw_target.startswith("/") or raw_target.startswith("//"):
            return self._not_found("absolute or invalid request target")
        parts = urlsplit(self.path)
        if self.command == "GET" and parts.path == EVENTS_PATH:
            return self._events(parts.query)
        try:
            target, directory_index = _resolve_file(self.server.root, parts.path)
        except _Refused as exc:
            return self._not_found(str(exc))
        except UnicodeDecodeError:
            return self._not_found("invalid path encoding")
        if directory_index and not parts.path.endswith("/"):
            # A directory asked for without its slash: redirect, so relative links resolve.
            self.send_response(HTTPStatus.MOVED_PERMANENTLY)
            self.send_header("Location", parts.path + "/" + (f"?{parts.query}" if parts.query else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        try:
            fd = _open_file(target)
        except OSError:
            return self._not_found("file open failed")
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return self._not_found("not a regular file")
            name = "index.html" if directory_index else target.name
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if ctype == "text/html":
                version = self.server.watcher.version
                data = fh.read()
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    pass  # Leave the original bytes and the page's charset declaration in charge.
                else:
                    ctype = "text/html; charset=utf-8"
                body = _inject(data, version)
            else:
                body = fh.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        return None

    def _events(self, query: str) -> None:
        """SSE: one ``reload`` event once the change counter passes ``since``, then close."""
        watcher = self.server.watcher
        try:
            since = int((parse_qs(query).get("since") or ["0"])[0])
        except ValueError:
            since = watcher.version
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                with watcher.changed:
                    if watcher.version <= since and not watcher.stopped.is_set():
                        watcher.changed.wait(_KEEPALIVE_S)
                    version = watcher.version
                if watcher.stopped.is_set():
                    return
                if version > since:
                    self.wfile.write(f"event: reload\ndata: {version}\n\n".encode())
                    self.wfile.flush()
                    return
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except OSError:  # the page went away
            return


def _inject(data: bytes, version: int) -> bytes:
    script = _RELOAD_SCRIPT.format(path=EVENTS_PATH, version=int(version)).encode()
    idx = data.lower().rfind(b"</body>")
    return data[:idx] + script + data[idx:] if idx >= 0 else data + script


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, root: Path, watcher: _Watcher, port: int):
        self.root = root
        self.watcher = watcher
        self.log = deque(maxlen=60)
        super().__init__((HOST, port), _Handler)


class StaticServer:
    """The folder server for one Preview run. Shaped like the dev server's ``Popen``."""

    stdout = None

    def __init__(self, root, *, port: int = 0, poll_s: float = _POLL_S):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(str(self.root))
        self.pid = os.getpid()
        self._watcher = _Watcher(self.root, poll_s)
        try:
            self._httpd = _HTTPServer(self.root, self._watcher, port)
        except OSError:
            self._watcher.stop()
            raise
        self.log = self._httpd.log
        self._exit: int | None = None
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="preview-static-http", daemon=True)
        self._thread.start()

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}/"

    @property
    def version(self) -> int:
        """How many changes the watcher has seen (the live-reload counter)."""
        return self._watcher.version

    def poll(self) -> int | None:
        return self._exit

    def stop(self) -> None:
        if self._exit is not None:
            return
        self._exit = 0
        self._watcher.stop()  # wakes and ends every open SSE stream
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


def serve(root, *, port: int = 0, poll_s: float = _POLL_S) -> StaticServer:
    """Start serving ``root`` on ``127.0.0.1`` (a free port unless ``port`` is given)."""
    return StaticServer(root, port=port, poll_s=poll_s)


__all__ = ["EVENTS_PATH", "HOST", "StaticServer", "resolve_request", "serve"]
