"""Next.js (Turbopack dev) element picks (ADR 0112), plugged into pick.Resolver.

Client components: the fiber's ``_debugStack`` frame is mapped through the chunk's
source map (Turbopack writes index maps with ``sections``). The map is fetched once
when Chrome reports the chunk parsed; a hot update's inline map for the same chunk
makes the stack ambiguous, exactly as for Vite.

Server components: React replays their frames as ``rsc://React/Server/...`` or
``about://React/Prerender/...``. The dev server's original-stack-frames endpoint
and its fallback source map for hot modules both describe the CURRENT compile.

Either way a line is reported exact only through ``pick.verify_line``: the source file
must be unchanged since the page loaded that script AND the line must hold the picked
JSX tag (a shifted old line can hold a different element with the same tag). The
load-time revision is the file's mtime against the page's ``performance.timeOrigin``;
a file edited since then has no trusted load-time snapshot, so it is labelled
approximate and the picker's reload-and-retry recovers it. Only an inline (hot-update)
map's own ``sourcesContent`` can be remapped without a reload.

Library components (``next/image`` and friends) resolve into node_modules; the owner
chain is climbed until a frame lands in the project, e.g. the app's ``<Image>`` line.

Not covered: Next.js with webpack (``webpack-internal://`` frames), monorepos
(Turbopack's ``[project]`` is then the workspace root, not the app), iframes, portals,
and React 18 (no ``_debugStack`` on fibers).
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlencode, urlsplit

from . import pick

_SERVER_FRAME = re.compile(r"((?:rsc|about)://React/[^/\s]+/\S+?):(\d+):(\d+)\)?$")
_METHOD = re.compile(r"^\s*at (\S+) \(")
_ENDPOINT = "/__nextjs_original-stack-frames"
_MAX_FRAMES = 64
_ERRORS = (KeyError, IndexError, TypeError, ValueError, RecursionError, AttributeError, OSError)


def project_path(raw: str, root: Path) -> str | None:
    """A Turbopack/Next source name as a project-relative POSIX path, or None."""
    if raw.startswith("file://"):
        raw = unquote(urlsplit(raw).path)
    else:
        raw = unquote(raw)
        if raw.startswith("turbopack://"):
            raw = raw[len("turbopack://"):].lstrip("/")
    if raw.startswith("[project]/"):
        raw = raw[len("[project]/"):]
    elif raw.startswith("["):  # [turbopack]/runtime, [next]/internal ...
        return None
    path = PurePosixPath(raw)
    if path.is_absolute():
        try:
            path = path.relative_to(root.as_posix())
        except ValueError:
            return None
    parts = [part for part in path.parts if part != "."]
    return "/".join(parts) or None


def _source_name(sm: dict, name: str) -> str:
    return sm["sourceRoot"].rstrip("/") + "/" + name if sm.get("sourceRoot") else name


def mapped_sources(root: Path, maps: tuple[str, ...]):
    """Project sources from the loaded chunks, including Turbopack index maps."""
    for data in dict.fromkeys(maps):
        prefix, _, encoded = data.partition(",")
        if not prefix.endswith(";base64"):
            continue
        try:
            sm = json.loads(base64.b64decode(encoded, validate=True))
            sections = sm.get("sections") or [{"map": sm}]
            for section in sections:
                part = section["map"]
                sources = part.get("sources")
                if not isinstance(sources, list) or len(part.get("sourceRoot") or "") > 4096:
                    continue
                for name in sources:
                    if not isinstance(name, str) or len(name) > 4096:
                        continue
                    path = project_path(_source_name(part, name), root)
                    if path and "node_modules" not in PurePosixPath(path).parts:
                        yield path
        except _ERRORS:
            continue


def _lookup(sm: dict, line: int, column: int, nested: bool = False):
    """(source name, sourcesContent or None, 1-based original line and column) for a 1-based
    generated position, through a plain or sectioned (index) map."""
    if "sections" in sm:
        if nested:
            return None
        chosen = None
        for section in sm["sections"]:
            offset = section["offset"]
            if (offset["line"], offset["column"]) <= (line - 1, column - 1):
                chosen = section
            else:
                break
        if chosen is None:
            return None
        offset = chosen["offset"]
        column = column - offset["column"] if line - 1 == offset["line"] else column
        return _lookup(chosen["map"], line - offset["line"], column, True)
    pos = pick._original(sm["mappings"], line, column)
    if not pos or pos[0] < 0 or pos[1] < 1:
        return None
    index, original, original_column = pos
    name = _source_name(sm, sm["sources"][index])
    content = sm.get("sourcesContent") or []
    loaded = content[index] if index < len(content) else None
    return name, loaded if isinstance(loaded, str) else None, original, original_column


def _server_file(file: str) -> str:
    """React's replayed server frame names the server chunk behind an rsc:// prefix
    and a ``?N`` instance counter; the dev server maps the chunk itself."""
    return re.sub(r"\?\d+$", "", re.sub(r"^(?:rsc|about)://React/[^/]+/", "", file))


def _jsx_tag(loaded: str, line: int, column: int | None) -> str:
    """Anonymous owners (next/image) need the opening tag at the mapped position."""
    if type(column) is not int or column < 1 or not 1 <= line <= len(loaded) + 1:
        return ""
    rows = loaded.split("\n", line)
    if line > len(rows):
        return ""
    # Source map columns count UTF-16 code units.
    row = rows[line - 1].encode("utf-16-le")[(column - 1) * 2:].decode("utf-16-le")
    match = re.match(r"<([\w$.-]+)(?=[\s/>]|$)", row)
    return match.group(1) if match else ""


class NextResolver:
    fetch_maps = True  # Turbopack chunks reference external maps (see pick.Picker)

    def __init__(self, root: Path, maps: dict[str, str], origin: str):
        self.ambiguous = False  # stopped at a chunk whose hot update reused its URL
        self.origin = origin
        self.root = root
        self.maps = maps

    async def resolve(self, cdp, element: dict) -> pick.Source | None:
        self.ambiguous = False
        frames = []  # (owner tag, kind, url, line, column, method)
        for owner in element["owners"][:16]:
            for frame in owner["stack"][:4096].splitlines():
                method = _METHOD.match(frame)
                method = method.group(1) if method else ""
                server = _SERVER_FRAME.search(frame)
                if server:
                    url, line, col = server.groups()
                    frames.append((owner["tag"], "server", url, int(line), int(col), method))
                    continue
                found = pick._FRAME.search(frame)
                if found and pick._project_module(found.group(1), self.origin):
                    url, line, col = found.groups()
                    frames.append((owner["tag"], "client", url, int(line), int(col), method))
        if not frames:
            return None
        loaded_at = await self._time_origin(cdp)
        server = await self._server_frames([f for f in frames if f[1] == "server"][:_MAX_FRAMES])
        served = iter(server)
        for tag, kind, url, line, col, _ in frames:
            try:
                if kind == "server":
                    try:
                        found = next(served)
                    except StopIteration:  # no corresponding response or beyond the batch limit
                        return None
                    if found is None:
                        found = await asyncio.to_thread(self._server_map, url, line, col)
                        if found is None:
                            return None
                    if found is False:  # ignore-listed library frame
                        continue
                    fetched = True
                else:
                    # A missing or ambiguous project map must not silently land
                    # the operator on a caller in another file.
                    data = self.maps.get(url)
                    if not data:
                        self.ambiguous = data == ""
                        return None
                    found = await asyncio.to_thread(self._map, data, line, col)
                    if found is None:
                        return None
                    fetched = data.startswith(pick.FETCHED_MAP)
                name, loaded, original, column = found
                path = project_path(name, self.root)
                if path is None or "node_modules" in PurePosixPath(path).parts:
                    continue
                if fetched or loaded is None:
                    # A fetched map may postdate the running chunk. Its snapshot only
                    # counts while the file is unchanged since the page loaded.
                    current = await self._unchanged(path, loaded_at)
                    loaded = current if loaded is None or loaded == current else None
                if not tag and loaded is not None:
                    tag = _jsx_tag(loaded, original, column)
                return pick.Source(path, original, tag, loaded)
            except _ERRORS:
                return None
        return None

    def _map(self, data: str, line: int, column: int):
        prefix, _, encoded = data.partition(",")
        if not prefix.endswith(";base64") or line < 1 or column < 1:
            return None
        return _lookup(json.loads(base64.b64decode(encoded, validate=True)), line, column)

    def _server_map(self, url, line, column):
        file = _server_file(url)
        if not file.startswith("file://") or "?id=" not in file or line < 1 or column < 1:
            return None
        # React escapes the virtual module URL one extra time. Decoding zero
        # or two times can return HTTP 200 with the enclosing chunk's map.
        query = urlencode({"filename": unquote(file)})
        raw = pick._fetch(self.origin + "/__nextjs_source-map?" + query)
        return _lookup(json.loads(raw), line, column)

    async def _time_origin(self, cdp) -> float | None:
        try:
            result = await cdp.call("Runtime.evaluate", expression="performance.timeOrigin",
                                    returnByValue=True)
            value = result["result"]["value"]
            return float(value) if isinstance(value, (int, float)) and value > 0 else None
        except (KeyError, TypeError, ValueError, RuntimeError):
            return None

    async def _unchanged(self, path: str, loaded_at: float | None) -> str | None:
        """The file as the page loaded it: its current text, provided it was last
        written before ``performance.timeOrigin``. Otherwise no snapshot."""
        if loaded_at is None:
            return None
        read = await asyncio.to_thread(pick._read_project, self.root, path)
        if read is None or read[1] / 1e6 >= loaded_at:
            return None
        return read[0]

    async def _server_frames(self, frames) -> list:
        """One POST for every server frame: same result as _lookup, False for a library frame,
        None where unresolved."""
        if not frames:
            return []
        body = {"frames": [{"file": _server_file(url), "methodName": method or "<unknown>",
                            "arguments": [], "line1": line, "column1": col,
                            "lineNumber": line, "column": col}
                           for _, _, url, line, col, method in frames],
                "isServer": True, "isEdgeServer": False, "isAppDirectory": True}
        try:
            raw = await asyncio.to_thread(pick._fetch, self.origin + _ENDPOINT, body)
            results = json.loads(raw)
        except (OSError, ValueError):
            return [None] * len(frames)  # virtual modules may still have source maps
        out = []
        for result in results if isinstance(results, list) else ():
            try:
                frame = result["value"]["originalStackFrame"] if result.get("status") == "fulfilled" else None
                if not frame:
                    out.append(None)
                    continue
                name = frame.get("file")
                line = frame.get("line1") or frame.get("lineNumber")
                column = frame.get("column1") or frame.get("column")
                if frame.get("ignored") or not name:
                    out.append(False)
                elif isinstance(line, int) and not isinstance(line, bool) and line >= 1:
                    out.append((name, None, line, column))
                else:
                    out.append(None)
            except (KeyError, TypeError, AttributeError):
                out.append(None)
        return out
