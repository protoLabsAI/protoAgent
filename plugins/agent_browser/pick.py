"""Workspace Preview element picks (ADR 0112). Never replace a client chunk map
at pick time: only Chrome knows which compilation produced a stack.
A resolver with ``fetch_maps`` (Next.js) has an external map fetched once,
when Chrome reports the script parsed, and must still prove the file unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re
import secrets
import time
import urllib.request
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urljoin, urlsplit

from . import boundaries

_MAX_SOURCE = 1 << 20
_MAX_MAP = 4 << 20
_AREA_LIMIT = 8
_STYLES = ("color", "background-color", "font-family", "font-size", "font-weight",
           "line-height", "display", "gap", "padding", "margin", "border", "border-radius",
           "box-shadow", "width", "height")

# Move in the DOM, not by hit-testing the midpoint of a neighbouring
# rectangle (it may be entirely covered by a child). Skip unrendered siblings.
_NAVIGATE = """function(path, move, handle) {
  const el = handle
    ? window[Symbol.for('protoagent.previewElements')]?.refs.get(handle)?.deref()
    : path.reduce((e, i) => i === 'shadow' ? e?.shadowRoot : e?.children[i], document.documentElement);
  if (handle && (!el?.isConnected || (el.ownerDocument && el.ownerDocument !== document))) return null;
  if (!move || !el) return el;
  const step = {parent: 'parentElement', child: 'firstElementChild',
                left: 'previousElementSibling', right: 'nextElementSibling'}[move];
  let next = el[step];
  if (move === 'parent' && !next) next = el.parentNode?.host;
  if (move === 'child' && el.shadowRoot) next = el.shadowRoot.firstElementChild;
  while (next && move !== 'parent' && !next.getClientRects().length)
    next = move === 'left' ? next.previousElementSibling : next.nextElementSibling;
  if (!next) return el;
  next.scrollIntoView({block:'nearest', inline:'nearest', behavior:'instant'});
  return next;
}"""

# Read the host fiber first. A library may create the DOM node in node_modules,
# in which case its owner's creation stack locates the component JSX in the app.
_INSPECT = """function(properties, summary = false, point = null) {
  const el = this.nodeType === 1 ? this : this.parentElement;
  const owners = [];
  let f = el[Object.keys(el).find(k => k.startsWith('__reactFiber$'))];
  for (let i = 0; f && i < 16; i++, f = f._debugOwner) {
    const type = f.type;
    const tag = i ? type?.displayName || type?.name || type?.render?.name || f.name : el.localName;
    owners.push({tag: String(tag || '').slice(0, 100),
                 stack: String(f._debugStack?.stack || '').slice(0, 4096)});
  }
  if (summary) return {tag: el.localName, text: (el.textContent || '').slice(0, 128), owners};
  const rect = el.getBoundingClientRect(), css = getComputedStyle(el);
  // Computed values lose var() references. Inline declarations still expose
  // them directly, without walking stylesheets or guessing from RGB values.
  const styles = {}, variableStyles = [];
  for (const name of properties) {
    styles[name] = css.getPropertyValue(name).slice(0, 128);
    if (el.style?.getPropertyValue?.(name)?.toLowerCase().includes('var(')) variableStyles.push(name);
  }
  const identity = ['id', 'href', 'src', 'name', 'aria-label', 'data-testid']
      .map(name => el.getAttribute(name)?.slice(0, 256));
  const uniqueId = !!el.id && el.id === identity[0] && el.getRootNode() === el.ownerDocument &&
      el.ownerDocument.querySelectorAll('#' + CSS.escape(el.id)).length === 1;
  // Page-local identity survives reordering, without pinning DOM nodes or CDP objects.
  const key = Symbol.for('protoagent.previewElements');
  if (!window[key]) {
    const refs = new Map();
    const page = crypto.getRandomValues(new Uint32Array(4)).join('-') + ':';
    window[key] = {page, refs, ids: new WeakMap(), serial: 0,
                   cleanup: new FinalizationRegistry(id => refs.delete(id))};
  }
  const reg = window[key];
  let handle = reg.ids.get(el);
  if (!handle) {
    handle = reg.page + ++reg.serial;
    reg.ids.set(el, handle);
    reg.refs.set(handle, new WeakRef(el));
    reg.cleanup.register(el, handle);
  }
  // Only reload recovery and legacy clients need a path. Cross open shadow roots
  // explicitly so their indexes are never interpreted as light DOM children.
  const path = [];
  for (let n = el; n.parentElement || n.parentNode?.host;) {
    const parent = n.parentElement || n.parentNode;
    path.unshift(Array.prototype.indexOf.call(parent.children, n));
    if (!n.parentElement) path.unshift('shadow');
    n = n.parentElement || parent.host;
  }
  function textRunAt([x, y]) {
    const node = document.caretPositionFromPoint
      ? document.caretPositionFromPoint(x, y)?.offsetNode
      : document.caretRangeFromPoint?.(x, y)?.startContainer;
    if (node?.nodeType !== 3 || node.parentElement !== el) return;
    // Carets snap to nearby text even in padding or past the end of a wrapped line.
    const range = document.createRange();
    range.selectNodeContents(node);
    if (![...range.getClientRects()].some(r =>
      x >= r.left && x < r.right && y >= r.top && y < r.bottom)) return;
    // Match text_edit.analyze: direct text children, including whitespace-only spacers.
    let index = 0;
    for (const child of el.childNodes) {
      if (child === node) return index;
      if (child.nodeType === 3) index++;
    }
  }
  return {tag: el.localName, handle, path, run_index: point ? textRunAt(point) : undefined,
          child: Array.from((el.shadowRoot || el).children || []).some(c => c.getClientRects().length),
          scroll: [window.scrollX, window.scrollY],
          size: [Math.round(rect.width), Math.round(rect.height)], text: (el.textContent || '').slice(0, 512),
          identity, uniqueId, styles, variableStyles, owners, page: `${globalThis.location?.pathname ?? ''}${globalThis.location?.search ?? ''}`.slice(0, 2048),
          rect: [Math.max(0, rect.left), Math.max(0, rect.top),
                 Math.min(innerWidth, rect.right), Math.min(innerHeight, rect.bottom)]};
}"""


# Compare rendered boxes rather than hit-testing a point (a child or overlay
# can cover the center). Count every match but only read text and React stacks
# for a bounded batch. DOM traversal order breaks ties between equal-sized boxes.
_AREA = """function([left, top, right, bottom], limit, inspect, styles, after) {
  let container, smallest = Infinity, total = 0;
  const inside = [], pending = [document.documentElement];
  while (pending.length) {
    const el = pending.pop();
    // Keep light DOM children too: a slot can render them inside a shadow tree.
    for (const child of el.children) pending.push(child);
    if (el.shadowRoot) for (const child of el.shadowRoot.children) pending.push(child);
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || r.right <= left || r.bottom <= top || r.left >= right || r.top >= bottom) continue;
    if (!el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) continue;
    const size = r.width * r.height;
    if (r.left <= left && r.top <= top && r.right >= right && r.bottom >= bottom) {
      // For equal-size nested wrappers prefer the descendant.
      if (size <= smallest) { container = el; smallest = size; }
    } else if (r.left >= left && r.top >= top && r.right <= right && r.bottom <= bottom) {
      const order = ++total;
      if (after && (size > after[0] || (size === after[0] && order <= after[1]))) continue;
      // Additional batches are only for source lookup. Both resolvers need a fiber.
      if (after && !Object.keys(el).some(k => k.startsWith('__reactFiber$'))) continue;
      if (inside.length === limit && size <= inside[limit - 1].size) continue;
      inside.push({el, size, order});
      inside.sort((a, b) => b.size - a.size);
      if (inside.length > limit) inside.pop();
    }
  }
  // A short page: html is only as tall as its content, so a drag past its end has no
  // container. The page itself contains the area (empty path, like any located pick).
  if (!container) container = document.documentElement;
  const result = inspect.call(container, styles);
  result.total = total;
  const last = inside.at(-1);
  result.after = inside.length === limit ? [last.size, last.order] : null;
  result.elements = inside.map(({el}) => inspect.call(el, [], true));
  return result;
}"""


# Where the numbered badges' elements are now. A pick is held by a WeakRef in a
# symbol-keyed page-global map (no DOM attribute), so it follows its element through scrolls
# and edits that move it; a node React replaced or removed reads as gone. The DOM
# path anchors a pick only when the map has no entry (a new document after a
# reload), and only if it still names the same tag.
_LOCATE = """function(items, includeOffscreen = false) {
  const key = Symbol.for('protoagent.previewPicks');
  const reg = window[key] || (window[key] = new Map());
  const out = {};
  const elements = window[Symbol.for('protoagent.previewElements')];
  const here = `${location.pathname ?? ''}${location.search ?? ''}`;
  for (const {key: id, path, tag, handle, reveal, page} of items) {
    const current = handle && elements && handle.startsWith(elements.page);
    let el = current ? elements.refs.get(handle)?.deref() : reg.get(id)?.deref();
    if (!current && !reg.has(id)) {
      const found = path.reduce((e, i) => i === 'shadow' ? e?.shadowRoot : e?.children[i], document.documentElement);
      if (found && found.localName === tag) { reg.set(id, new WeakRef(found)); el = found; }
    }
    if (!el || !el.isConnected) { out[id] = null; continue; }
    // A variation flip asks for its element in view (the only scroll a locate makes), and
    // only on the page it was picked on: elsewhere the path may name an unrelated element.
    // An element already wholly in view stays where it is.
    let r = el.getBoundingClientRect();
    if (!includeOffscreen && reveal && page === here &&
        (r.top < 0 || r.left < 0 || r.bottom > innerHeight || r.right > innerWidth)) {
      el.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'instant'});
      r = el.getBoundingClientRect();
    }
    out[id] = (r.width || r.height) && (includeOffscreen ||
      (r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight))
      ? [r.left, r.top, r.right, r.bottom] : null;
  }
  return [location.origin, innerWidth, innerHeight, out];
}"""


def _valid_path(path) -> bool:
    return (isinstance(path, list) and len(path) <= 256
            and all(i == "shadow" or (type(i) is int and 0 <= i < 1_000_000) for i in path))


def _valid_handle(handle) -> bool:
    return handle is None or (isinstance(handle, str) and 0 < len(handle) <= 64)


def _valid_page(page) -> bool:
    return page is None or (isinstance(page, str) and len(page) <= 2048)


def _locate_items(items) -> list[dict]:
    if not isinstance(items, list) or len(items) > 64:
        raise ValueError
    clean = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError
        key, path, tag = item.get("key"), item.get("path"), item.get("tag")
        if not (isinstance(key, str) and 0 < len(key) <= 64 and isinstance(tag, str) and len(tag) <= 100
                and _valid_path(path) and _valid_handle(item.get("handle")) and _valid_page(item.get("page"))):
            raise ValueError
        clean.append({"key": key, "path": path, "tag": tag, "handle": item.get("handle"),
                      "reveal": item.get("reveal") is True, "page": item.get("page")})
    return clean


@dataclass(frozen=True)
class Source:
    """Resolver contract: 1-based original line and JSX tag, plus the *loaded*
    source if known. A missing snapshot can never substantiate an exact line."""
    path: str
    line: int
    tag: str
    loaded: str | None


class Resolver(Protocol):
    async def resolve(self, cdp, element: dict) -> Source | None: ...


def verify_line(source: Source, current: str) -> tuple[int, str]:
    """Shared by framework resolvers. Only remap an unambiguous unchanged line
    outside the edited span (a common prefix/suffix diff, linear even on repeats)."""
    line, old = source.line, source.loaded
    uncertain = (line, "approximate")
    if old is None or not re.fullmatch(r"[\w$.-]+", source.tag):
        return uncertain
    tag = re.compile(r"<" + re.escape(source.tag) + r"(?=[\s/>]|$)")
    before = old.split("\n")
    i = line - 1
    if not 0 <= i < len(before) or not tag.search(before[i]):
        return uncertain
    if old == current:
        return line, "exact"
    after = current.split("\n")
    if before.count(before[i]) != 1 or after.count(before[i]) != 1:
        return uncertain
    j = after.index(before[i])
    if (i == j and before[:i] == after[:j]) or before[i:] == after[j:]:
        if tag.search(after[j]):
            return j + 1, "remapped"
    return uncertain


# Source map v3 uses signed base64 VLQ deltas. Columns reset on every generated
# line. Source index and original positions carry across lines.
_DIGITS = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}


def _segment(segment: str) -> list[int]:
    fields = []
    value = shift = 0
    for c in segment:
        digit = _DIGITS[c]
        value |= (digit & 31) << shift
        if digit < 32:
            fields.append(-(value >> 1) if value & 1 else value >> 1)
            value = shift = 0
        else:
            shift += 5
            if shift > 30:
                raise ValueError
    if shift or len(fields) not in (1, 4, 5):
        raise ValueError
    return fields


def _original(mapping: str, line: int, column: int) -> tuple[int, int, int] | None:
    index = original = original_column = 0
    for n, row in enumerate(mapping.split(";", line), 1):
        generated = 0
        match = None
        for entry in row.split(",") if row else ():
            fields = _segment(entry)
            generated += fields[0]
            if n == line and generated > column - 1:
                break
            if len(fields) == 1:
                match = None
            else:
                index += fields[1]
                original += fields[2]
                original_column += fields[3]
                match = (index, original + 1, original_column + 1)
        if n == line:
            return match
    return None


_FRAME = re.compile(r"(https?://[^\s]+?):(\d+):(\d+)\)?$")


def _project_module(url: str, origin: str) -> bool:
    return (len(url) <= 4096 and url.startswith(origin + "/")
            and not any(part in url for part in ("/node_modules/", "/.vite/deps/", "/@vite/", "/@react-refresh")))


class ViteResolver:
    def __init__(self, root: Path, maps: dict[str, str], origin: str):
        self.origin = origin
        self.root = root
        self.maps = maps

    async def resolve(self, cdp, element: dict) -> Source | None:
        for owner in element["owners"][:16]:
            for frame in owner["stack"][:4096].splitlines():
                found = _FRAME.search(frame)
                if not found:
                    continue
                url, line, col = found.groups()
                if not _project_module(url, self.origin):
                    continue
                # Once a project frame is found, a missing or ambiguous map must
                # not silently land the operator on a caller in another file.
                data = self.maps.get(url)
                if not data:
                    return None
                try:
                    source = await asyncio.to_thread(self._map, url, data, int(line), int(col), owner["tag"])
                except (KeyError, IndexError, TypeError, ValueError, RecursionError, AttributeError):
                    return None
                if source is None or "node_modules" not in Path(source.path).parts:
                    return source
        return None

    def _map(self, url, data, line, column, tag):
        prefix, _, encoded = data.partition(",")
        if not prefix.endswith(";base64") or not (1 <= line <= len(data) and column > 0):
            return None
        sm = json.loads(base64.b64decode(encoded, validate=True))
        pos = _original(sm["mappings"], line, column)
        if not pos or pos[0] < 0 or pos[1] < 1:
            return None
        index, original, _ = pos
        module = Path(unquote(urlsplit(url).path).lstrip("/"))
        path = Path(sm.get("sourceRoot") or "") / unquote(sm["sources"][index])
        if path.is_absolute():
            path = path.relative_to(self.root)
        elif path != module:
            path = module.parent / path
        content = sm.get("sourcesContent") or []
        loaded = content[index] if index < len(content) else None
        return Source(path.as_posix(), original, tag, loaded if isinstance(loaded, str) else None)


_RESOLVERS: dict[str, type] = {"vite": ViteResolver}
FETCHED_MAP = "data:application/json;x-fetched;base64,"


@contextmanager
def _project_file(root: Path, relative: str):
    """Use the same project fence for source reads and reload timestamp checks."""
    from tools.code_workspace import hidden, pinned_directory
    from tools.fs_view import open_regular

    path = Path(relative)
    if (not path.name or path.is_absolute() or path.anchor or ".." in path.parts or hidden(relative)
            or "\\" in relative or "node_modules" in path.parts):
        raise ValueError("Not a project source")
    target = root / path
    # Refuse links at every level, including aliases of hidden or external files.
    with pinned_directory(target.parent) as fd:
        if fd is None and target.resolve(strict=True) != target:
            raise ValueError("Not a project source")
        with open_regular(target if fd is None else Path(target.name), dir_fd=fd) as file:
            yield file


def _read_project(root: Path, relative: str) -> tuple[str, int] | None:
    """Fenced read of a project-relative source: (text, mtime_ns), or None if refused."""
    try:
        with _project_file(root, relative) as file:
            mtime = os.fstat(file.fileno()).st_mtime_ns
            data = file.read(_MAX_SOURCE + 1)
        if len(data) > _MAX_SOURCE:
            return None
        return data.decode("utf-8"), mtime
    except (OSError, ValueError, RuntimeError):
        return None


def _verify(root: Path, source: Source):
    read = _read_project(root, source.path)
    if read is None:
        return None
    line, status = verify_line(source, read[0])
    return Path(source.path).as_posix(), line, status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx raises instead of leaving the dev server's origin


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
_MAX_FETCH = _MAX_MAP * 3 // 4  # still fits the map store once base64-encoded


def _fetch(url: str, body: dict | None = None) -> bytes:
    """GET (or POST JSON to) the local dev server, bounded. Blocking: run in a thread."""
    request = urllib.request.Request(url, method="GET" if body is None else "POST",
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    with _OPENER.open(request, timeout=3) as response:
        data = response.read(_MAX_FETCH + 1)
    if len(data) > _MAX_FETCH:
        raise ValueError("response too large")
    return data


def _crop(frame, rect):
    """Crop the already streamed JPEG in device pixels, without a second paint."""
    from PIL import Image

    jpeg, md = frame
    with Image.open(io.BytesIO(jpeg)) as image:
        sx = image.width / md["deviceWidth"]
        sy = image.height / md["deviceHeight"]
        left, top, right, bottom = rect
        crop = image.crop((math.floor(left * sx), math.floor(top * sy),
                           math.ceil(right * sx), math.ceil(bottom * sy)))
        crop.thumbnail((1024, 1024))
        output = io.BytesIO()
        crop.save(output, "JPEG", quality=85)
        return base64.b64encode(output.getvalue()).decode("ascii")


async def _screenshot(cdp, rect, scroll, viewport):
    frame = cdp.last_frame
    if frame:
        md = frame[1]
        if ((md.get("deviceWidth"), md.get("deviceHeight")) == viewport
                and (md.get("scrollOffsetX", 0), md.get("scrollOffsetY", 0)) == scroll):
            return await asyncio.to_thread(_crop, frame, rect)
    # No matching screencast frame yet (e.g. immediately after a scroll).
    left, top, right, bottom = rect
    clip = {"x": left + scroll[0], "y": top + scroll[1], "width": right - left,
            "height": bottom - top, "scale": min(1, 1024 / max(right - left, bottom - top))}
    return (await cdp.call("Page.captureScreenshot", format="jpeg", quality=85, clip=clip))["data"]


async def _try_screenshot(cdp, rect, scroll, viewport) -> str | None:
    try:
        return await _screenshot(cdp, rect, scroll, viewport)
    except Exception:  # A failed JPEG crop or Chrome capture must not discard the pick.
        return None


def _prepare_jpeg():
    # Keep Pillow's first decoder import out of the click path.
    from PIL import Image
    Image.preinit()


_ds_check = None
_DESIGN_PREFIX = ("Nearest design tokens for the computed styles. "
                  "The source may already use them; read it before changing anything.\n")
_package_cache: dict[Path, tuple[int, frozenset[str]]] = {}
_design_calls: dict[tuple, asyncio.Task] = {}
_design_warmups: set[asyncio.Task] = set()


def bind_design_tools(all_tools, config):
    """Late factory sees the installed tools after the operator's disabled list."""
    global _ds_check
    _ds_check = next((t for t in all_tools if t.name == "ds_check"), None)


def _package_dependencies(root: Path, directory: Path) -> frozenset[str] | None:
    """Only a missing manifest permits walking up to the next workspace."""
    relative = directory / "package.json"
    path = root / relative
    try:
        with _project_file(root, relative.as_posix()) as file:
            mtime = os.fstat(file.fileno()).st_mtime_ns
            cached = _package_cache.get(path)
            if cached and cached[0] == mtime:
                return cached[1]
            data = file.read(_MAX_SOURCE + 1)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RuntimeError):
        return frozenset()
    try:
        package = json.loads(data.decode("utf-8")) if len(data) <= _MAX_SOURCE else {}
    except (ValueError, RecursionError):
        package = {}
    dependencies = set()
    if isinstance(package, dict):
        for key in ("dependencies", "devDependencies"):
            if isinstance(package.get(key), dict):
                dependencies.update(package[key])
    names = frozenset(dependencies)
    if len(_package_cache) >= 128:
        _package_cache.clear()
    _package_cache[path] = mtime, names
    return names


def _nearest_dependencies(root: Path, source: Source) -> frozenset[str]:
    # A map may name a missing file or a path outside the project. Apply the
    # same fence as source verification before trusting its parent directories.
    try:
        with _project_file(root, source.path):
            parents = Path(source.path).parents
    except (OSError, ValueError, RuntimeError):
        return frozenset()
    for directory in parents[:-1]:  # The project root is always checked separately.
        names = _package_dependencies(root, directory)
        if names is not None:
            return names
    return frozenset()


def _uses_design_system(root: Path, source: Source | None, packages: list[str]) -> bool:
    if source and not _nearest_dependencies(root, source).isdisjoint(packages):
        return True
    names = _package_dependencies(root, Path("."))
    return bool(names and not names.isdisjoint(packages))


def _design_value(value: str) -> bool:
    value = value.strip().lower()
    if value in {"", "0", "0px", "normal", "none", "auto", "transparent"} or "var(" in value:
        return False
    # Alpha follows a slash in modern CSS, or the third comma in legacy
    # rgba()/hsla(). A zero final channel in e.g. rgb(255, 0, 0) is opaque.
    return not re.fullmatch(
        r"(?:rgba?|hsla?|color|hwb|oklch|oklab|lab|lch)\((?:[^()]+/|(?:[^(),]+,){3})"
        r"\s*[+-]?(?:0+|0*\.0+)%?\s*\)", value)


async def _design_report(tool, tag, css):
    # ds_check accepts JSX and CSS literals and suggests DS components and tokens.
    try:
        report = await tool.ainvoke({"filename": "Pick.tsx", "code": f"<{tag} />\nconst style = `{css}`"})
        if isinstance(report, str) and report.strip() and not report.startswith(("ds_check error", "Error:")):
            return (_DESIGN_PREFIX + report)[:2048]
    except Exception:  # optional plugin unavailable or not configured
        pass
    return None


async def _design_match(root: Path, source: Source | None, tag: str, styles: dict[str, str] | None,
                        variables: Iterable[str] = ()) -> str | None:
    tool = _ds_check
    metadata = getattr(tool, "metadata", None) or {}
    packages = metadata.get("packages") if isinstance(metadata, dict) else None
    if not isinstance(packages, list) or not packages or not all(isinstance(p, str) and p for p in packages):
        return None
    # Only the explicit warm-up (None) may send a bare tag.
    css = ""
    if styles is not None:
        css = "; ".join(f"{k}: {v}" for k, v in styles.items() if k not in variables and _design_value(v))
        if not css:
            return None
    try:
        async with asyncio.timeout(0.15):
            if not await asyncio.to_thread(_uses_design_system, root, source, packages):
                return None
            # Only share live calls. The plugin owns caching and invalidation
            # of completed reports, including ones that arrive after a pick.
            key = (asyncio.get_running_loop(), id(tool), tag, css)
            task = _design_calls.get(key)
            if task is None:
                task = asyncio.create_task(_design_report(tool, tag, css))
                _design_calls[key] = task
                task.add_done_callback(lambda _: _design_calls.pop(key, None))
            return await asyncio.shield(task)
    except TimeoutError:
        return None


def warm_design(root: str):
    """Before the first click only the root package is known."""
    if _ds_check is not None:
        task = asyncio.create_task(_design_match(Path(root), None, "div", None))
        _design_warmups.add(task)
        task.add_done_callback(_design_warmups.discard)


def _hmr_socket(framework: str, url: str, protocols: str) -> bool:
    """Is this WebSocket the dev server's HMR client? Vite's client opens it with the
    ``vite-hmr`` subprotocol (on any host/port ``server.hmr`` names); Next.js (webpack
    and Turbopack) connects to ``/_next/webpack-hmr``."""
    if framework == "vite":
        return "vite-hmr" in (p.strip() for p in protocols.split(","))
    if framework == "next":
        return urlsplit(url).path.endswith("/_next/webpack-hmr")
    return False


# A save can precede Page.reload while the dev server still serves its old module.
_RELOAD_LOOKBACK_NS = 300_000_000
_HMR_SETTLE_S = 0.05
# Vite's watcher invalidates a module some time after the write: a retry sent sooner is
# served the old code and its HMR socket opens too late for the update.
_WRITE_SETTLE_NS = 300_000_000
_SETTLE_POLL_S = 0.05
_SETTLE_CAP_S = 2.0


def _recent_source(root: Path, paths: Iterable[str | None], since_ns: int) -> bool:
    """Editor and shell writes don't publish fs.changed. Check metadata only."""
    seen = set()
    for path in paths:
        if not path or len(path) > 4096 or path in seen:
            continue
        if len(seen) >= 4096:  # bound filesystem work even for a large index map
            break
        seen.add(path)
        try:
            with _project_file(root, path) as file:
                if os.fstat(file.fileno()).st_mtime_ns >= since_ns:
                    return True
        except (OSError, ValueError, RuntimeError):
            continue  # missing, virtual or outside the project
    return False


class Picker:
    """One per CDP connection. The full script URL (including Vite's ?t=)
    identifies a compilation. Never collapse hot updates onto the old URL."""

    def __init__(self, cdp, manager):
        self.cdp = cdp
        self.manager = manager
        self.maps: dict[str, str] = {}
        self._vite_scripts: set[str] = set()  # plain JS may have no source map
        self._map_bytes = 0
        self._origin = ""
        self._loaded = asyncio.Event()
        self._generation = 0
        self._fetch_maps = False
        self._fetches: set[asyncio.Task] = set()
        # Set while a pick's own reload watches for the page's HMR client (the framework).
        self._hmr_framework = ""
        self._hmr = asyncio.Event()
        self._sockets: dict[str, str] = {}
        self._reloads_sent = 0

    def _event(self, method, params):
        if method == "Page.frameNavigated" and not params["frame"].get("parentId"):
            self.maps.clear()
            self._vite_scripts.clear()
            self._map_bytes = 0
            self._generation += 1
            self._loaded.clear()
            self._fetches.clear()  # an in-flight fetch drops its result on the generation check
            self._hmr.clear()      # only the new document's socket counts
            self._sockets.clear()
        elif method == "Page.loadEventFired":
            self._loaded.set()
        elif method == "Network.webSocketCreated":
            if self._hmr_framework and len(self._sockets) < 64:
                self._sockets[str(params.get("requestId"))] = str(params.get("url", ""))[:2048]
        elif method == "Network.webSocketHandshakeResponseReceived":
            url = self._sockets.pop(str(params.get("requestId")), None)
            response = params.get("response") or {}
            headers = {str(k).lower(): str(v) for k, v in (response.get("headers") or {}).items()}
            if (url is not None and self._hmr_framework and response.get("status") == 101
                    and _hmr_socket(self._hmr_framework, url, headers.get("sec-websocket-protocol", ""))):
                self._hmr.set()
        elif method == "Debugger.scriptParsed":
            url = params.get("url", "")
            data = params.get("sourceMapURL", "")
            if not _project_module(url, self._origin):
                return
            if not self._fetch_maps and len(self._vite_scripts) < 512:
                self._vite_scripts.add(url)
            if self._fetch_maps and data and not data.startswith("data:") and len(self._fetches) < 512:
                task = asyncio.get_running_loop().create_task(
                    self._fetch_map(url, urljoin(url, data), self._generation))
                self._fetches.add(task)
                task.add_done_callback(self._fetches.discard)
                return
            self._store_map(url, data)

    def _store_map(self, url, data):
        if url in self.maps:
            if self.maps[url] != data:  # ambiguous stack, no safe snapshot
                self.maps[url] = ""
        elif (data.startswith("data:application/json") and len(data) <= _MAX_MAP
              and self._map_bytes + len(data) <= 16 << 20 and len(self.maps) < 512):
            self.maps[url] = data
            self._map_bytes += len(data)

    async def _fetch_map(self, url, target, generation):
        """Snapshot an external map as soon as its script is parsed. The stored
        prefix marks it fetched: resolvers must not trust its sourcesContent alone."""
        if not target.startswith(self._origin + "/"):
            return
        try:
            data = await asyncio.to_thread(_fetch, target)
        except (OSError, ValueError):
            return
        if generation == self._generation and self._origin:
            self._store_map(url, FETCHED_MAP + base64.b64encode(data).decode("ascii"))

    async def disable(self):
        if self._origin:
            self.cdp.pick_event = None
            self._origin = ""
            self.maps.clear()
            self._vite_scripts.clear()
            self._map_bytes = 0
            for task in self._fetches:
                task.cancel()
            self._fetches.clear()
            await self.cdp.call("Debugger.disable")

    async def prepare(self):
        """Debugger.enable replays scriptParsed even when attaching after load."""
        server = self.manager.server
        if not server or not server.url_seen.is_set() or not server.running():
            raise ValueError
        url = urlsplit(server.url)
        origin = f"{url.scheme}://{url.netloc}"
        factory = _RESOLVERS.get(server.command.framework)
        if origin == self._origin and self._fetch_maps == bool(getattr(factory, "fetch_maps", False)):
            return server
        await self.disable()
        self._fetch_maps = bool(getattr(factory, "fetch_maps", False))
        self._origin = origin
        self.cdp.pick_event = self._event
        try:
            await asyncio.gather(self.cdp.call("Debugger.enable"), asyncio.to_thread(_prepare_jpeg))
            await self.cdp.call("Debugger.setSkipAllPauses", skip=True)
            return server
        except Exception:
            await self.disable()
            raise

    async def _reload(self, hmr: bool):
        """Reload and wait for the load event (5 s, raising as before), then for the page's
        HMR client to connect within the same 5 s. A timeout on that second wait is not
        a failure: a page without HMR still loaded."""
        loop = asyncio.get_running_loop()
        self._loaded.clear()
        self._hmr.clear()
        self._sockets.clear()
        deadline = loop.time() + 5
        await self.cdp.call("Page.reload", ignoreCache=True)
        self._reloads_sent += 1
        await asyncio.wait_for(self._loaded.wait(), 5)
        if hmr:
            try:
                await asyncio.wait_for(self._hmr.wait(), max(0.0, deadline - loop.time()))
            except TimeoutError:
                return
            await asyncio.sleep(_HMR_SETTLE_S)
            if self._fetches:  # Next.js maps may still be arriving after load
                await asyncio.wait(set(self._fetches), timeout=max(0.0, deadline - loop.time()))

    async def _reload_fresh(self, server, root: Path, picked: str | None) -> None:
        """Retry once if a write could have missed the reloading page's HMR socket."""
        framework = server.command.framework
        generation = self._generation
        version = server.change_version
        hmr = False
        if framework in ("vite", "next"):
            try:
                await self.cdp.call("Network.enable")
                hmr = True
            except RuntimeError:
                pass  # without the signal: wait for the load event only, as before
        self._hmr_framework = framework if hmr else ""
        try:
            if self._generation != generation or self.manager.server is not server or not server.running():
                raise ValueError
            # Navigation clears the caches. Retain scripts for this check only in
            # case the reload doesn't replay a script or an external map fails.
            previous = tuple(self.maps.values() if framework == "next" else self._vite_scripts)
            # File mtimes use wall time, unlike the event loop's timeout clock.
            since_ns = time.time_ns() - _RELOAD_LOOKBACK_NS
            await self._reload(hmr)
            # Server components may only be known from the picked stack. Client
            # modules can change independently of the element being picked.
            if framework == "next":
                paths = mapped_sources(root, previous + tuple(self.maps.values()))
            else:
                urls = previous + tuple(self._vite_scripts)
                paths = (unquote(urlsplit(url).path).lstrip("/") for url in urls)
            tracked = tuple(chain([picked], paths))
            changed = await asyncio.to_thread(_recent_source, root, tracked, since_ns)

            def current():
                return (self._generation == generation + 1
                        and self.manager.server is server and server.running())

            if (changed or server.change_version != version) and current():
                await self._settle_writes(root, tracked)
                if current():  # the pick or page may have moved on while waiting
                    await self._reload(False)
        finally:
            self._hmr_framework = ""
            self._sockets.clear()
            if hmr:
                try:
                    await self.cdp.call("Network.disable")
                except RuntimeError:
                    pass

    async def _settle_writes(self, root: Path, tracked: tuple) -> None:
        """Before the retry, wait until no tracked file is younger than the dev server's
        watcher needs (polled, capped at ~2 s from the decision). Only called on the retry
        path, so a pick with no recent write never waits here."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_CAP_S
        while await asyncio.to_thread(_recent_source, root, tracked, time.time_ns() - _WRITE_SETTLE_NS):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(_SETTLE_POLL_S, remaining))

    async def _inspect(self, x, y, *, path=None, move=None, handle=None, area=None, after=None, hover=False):
        cdp = self.cdp
        state = await cdp.call("Runtime.evaluate", returnByValue=True,
                               expression="[location.origin, window.scrollX, window.scrollY, innerWidth, innerHeight]")
        origin, sx, sy, w, h = state["result"]["value"]
        if origin != self._origin:
            raise ValueError
        if area is not None:
            if area[2] > min(w, 8192) or area[3] > min(h, 8192):
                raise ValueError
            expr = (f"({_AREA})({json.dumps(area)}, {_AREA_LIMIT}, {_INSPECT}, "
                    f"{json.dumps(_STYLES)}, {json.dumps(after)})")
            result = await cdp.call("Runtime.evaluate", expression=expr, returnByValue=True)
            element = result["result"]["value"]
            if not element:
                raise ValueError
            return element, (sx, sy), (w, h)
        arguments = [{"value": _STYLES}]
        if path is None and handle is None:
            if not (0 <= x < w and 0 <= y < h):
                raise ValueError
            if hover:
                # Caret APIs take viewport coordinates, unlike DOM.getNodeForLocation.
                arguments.extend([{"value": False}, {"value": [x, y]}])
            node = await cdp.call("DOM.getNodeForLocation", x=math.floor(x + sx), y=math.floor(y + sy))
            obj = await cdp.call("DOM.resolveNode", backendNodeId=node["backendNodeId"])
            oid = obj["object"]["objectId"]
        else:
            if not _valid_handle(handle) or (handle is None and not _valid_path(path)):
                raise ValueError
            if move not in (None, "parent", "child", "left", "right"):
                raise ValueError
            args = [path if handle is None else None, move, handle]
            expr = f"({_NAVIGATE})(...{json.dumps(args)})"
            obj = await cdp.call("Runtime.evaluate", expression=expr)
            oid = obj["result"].get("objectId")
            if not oid:
                raise ValueError
        try:
            result = await cdp.call("Runtime.callFunctionOn", objectId=oid, functionDeclaration=_INSPECT,
                                    arguments=arguments, returnByValue=True)
        finally:
            await cdp.call("Runtime.releaseObject", objectId=oid)
        element = result["result"]["value"]
        left, top, right, bottom = element["rect"]
        if not (0 <= left < right <= min(w, 8192) and 0 <= top < bottom <= min(h, 8192)):
            raise ValueError
        return element, tuple(element["scroll"]) if move else (sx, sy), (w, h)

    async def _resolve(self, resolver: Resolver | None, element: dict):
        if resolver and self._fetches:
            await asyncio.wait(set(self._fetches), timeout=3)
        return await resolver.resolve(self.cdp, element) if resolver else None

    async def _location(self, root, source):
        if source:
            return await asyncio.to_thread(_verify, root, source)
        return None

    @staticmethod
    def _cursor(element, viewport):
        owners = element.get("owners", [])
        return {"handle": element.get("handle"), "path": element.get("path", []), "child": element.get("child", False),
                "rect": element["rect"], "viewport": viewport, "size": element.get("size"),
                "tag": element["tag"][:100],
                **({"run_index": element["run_index"]} if type(element.get("run_index")) is int else {}),
                **({"page": element["page"][:2048]} if isinstance(element.get("page"), str) else {}),
                "component": next((o["tag"][:100] for o in owners[1:] if o.get("tag")), "")}

    async def locate(self, items, *, include_offscreen=False) -> dict:
        """Viewport-relative rects, omitting off-screen elements by default.
        A variation flip can request ``reveal`` on the picked page (§4.8).
        Crops use ``include_offscreen`` and never scroll the page."""
        items = _locate_items(items)
        server = self.manager.server
        if not server or not server.running():
            raise ValueError
        url = urlsplit(server.url)
        expr = f"({_LOCATE})({json.dumps(items)}, {json.dumps(include_offscreen)})"
        result = await self.cdp.call("Runtime.evaluate", expression=expr, returnByValue=True)
        origin, w, h, rects = result["result"]["value"]
        if origin != f"{url.scheme}://{url.netloc}":   # the tab left the preview: nothing to anchor
            rects = {}
        return {"t": "pick-locate", "rects": rects, "viewport": [w, h]}

    async def inspect(self, x, y, *, path=None, move=None, handle=None):
        """Hover or move the keyboard cursor without resolving source or reloading."""
        await self.prepare()
        element, _, viewport = await self._inspect(x, y, path=path, move=move, handle=handle, hover=True)
        return {"t": "pick-hover", "cursor": self._cursor(element, viewport)}

    async def pick_area(self, rect: dict) -> dict:
        """A drag uses the same viewport CSS coordinates as a click."""
        x, y, w, h = (rect[k] for k in ("x", "y", "w", "h"))
        if not all(type(v) in (int, float) and 0 <= v <= 8192 for v in (x, y, w, h)):
            raise ValueError
        if w <= 4 or h <= 4:
            return await self.pick(x, y)
        return await self._pick(x, y, area=[x, y, x + w, y + h])

    async def pick(self, x, y, *, path=None, move=None, handle=None) -> dict:
        return await self._pick(x, y, path=path, move=move, handle=handle)

    async def _unlisted_location(self, area, scroll, element, root, new_resolver):
        """Look beyond the eight summaries only if none of them has a source."""
        after = element["after"]
        try:
            # Bound extra work on large pages with missing or unusable maps.
            async with asyncio.timeout(3):
                for _ in range(_AREA_LIMIT, element["total"], _AREA_LIMIT):
                    if not after:
                        break
                    batch, pos, _ = await self._inspect(*area[:2], area=area, after=after)
                    if pos != scroll or any(batch[k] != element[k] for k in ("handle", "total", "rect")):
                        break
                    for child in batch["elements"][:_AREA_LIMIT]:
                        source = await self._resolve(new_resolver(), child)
                        if found := await self._location(root, source):
                            return found
                    after = batch["after"]
        except (RuntimeError, TimeoutError, KeyError, ValueError):
            pass  # Losing the container during fallback must not discard the pick.
        return None

    async def _pick(self, x, y, *, path=None, move=None, handle=None, area=None) -> dict:
        server = await self.prepare()
        root = Path(server.root).resolve()
        factory = _RESOLVERS.get(server.command.framework)
        # Next's ambiguous flag belongs to one lookup. Inner elements must
        # never trigger or suppress a reload of the containing element.
        def new_resolver():
            return factory(root, self.maps, self._origin) if factory else None

        resolver = new_resolver()
        generation = self._generation
        element, scroll, viewport = await self._inspect(x, y, path=path, move=move, handle=handle, area=area)
        tag = element["tag"][:100]
        styles = {k: element["styles"][k][:128] for k in _STYLES if k in element["styles"]}
        elements = element["elements"][:_AREA_LIMIT] if area else []
        screenshot, source, *sources = await asyncio.gather(
            _try_screenshot(self.cdp, area or element["rect"], scroll, viewport),
            self._resolve(resolver, element),
            *(self._resolve(new_resolver(), child) for child in elements))
        design = await _design_match(root, source, tag, styles, element.get("variableStyles", ()))
        # Check the disk after any slow optional design tool, immediately before delivery.
        location = await self._location(root, source)
        if self._generation != generation or self.manager.server is not server or not server.running():
            raise ValueError
        original_handle = element.get("handle")
        reloaded = False
        if location is None and getattr(resolver, "ambiguous", False):
            # A hot update reused the chunk URL (Next.js): only a reload can tell
            # which compilation runs, so retry without a file to hold it to.
            location = (None, None, "approximate")
        if location and location[2] == "approximate":
            # Last resort. Keep the original crop and don't substitute a different
            # element if the layout or page state changes across a reload.
            sent = self._reloads_sent
            try:
                try:
                    await self._reload_fresh(server, root, location[0])
                finally:
                    reloads = self._reloads_sent - sent
                    reloaded = reloads > 0
                # Chrome may reset scroll on reload. Allow React to paint before
                # restoring the original viewport, then hit-test it just once.
                sx, sy = map(float, scroll)
                await self.cdp.call("Runtime.evaluate", awaitPromise=True, expression=(
                    "new Promise(done => requestAnimationFrame(() => {"
                    f"window.scrollTo({{left:{sx},top:{sy},behavior:'instant'}});"
                    "requestAnimationFrame(() => done(true)); }))"))
                retry, _, _ = await self._inspect(x, y, area=area,
                                                  path=element.get("path") if path is not None or handle else None)
                # Next Fast Refresh preserves state (e.g. a counter) that reload
                # resets. A unique, untruncated ID on both pages can anchor the
                # same element even when that state changes its visible text.
                same_id = (server.command.framework == "next"
                           and element.get("uniqueId") and retry.get("uniqueId"))
                if (self._generation == generation + reloads
                        and all(element[k] == retry[k] for k in ("tag", "identity"))
                        and (element["text"] == retry["text"] or same_id)):
                    # Carry the verified replacement's handle into the new page.
                    element["handle"] = retry.get("handle")
                    element["path"] = retry.get("path", [])
                    fresh = await self._location(root, await self._resolve(resolver, retry))
                    if (fresh and location[0] in (None, fresh[0]) and fresh[2] != "approximate"
                            and self._generation == generation + reloads):
                        location = fresh
            except (RuntimeError, TimeoutError, KeyError, ValueError):
                pass
        path, line, status = location or (None, None, "approximate")
        cursor = self._cursor(element, viewport)
        content = {"tag": tag, "text": element["text"][:512], "styles": styles,
                   "component": cursor["component"], "size": cursor["size"],
                   "file": path, "design_system": design}
        if area:
            # Verify the original shortlist against disk after any reload.
            current = self._generation
            locations = await asyncio.gather(*(self._location(root, s) for s in sources))
            summaries = []
            for child, found in zip(elements, locations):
                file, row, confidence = found or (None, None, "approximate")
                summaries.append({"tag": child["tag"][:100], "text": child["text"][:128],
                                  "file": file, "line": row, "line_status": confidence})
            total = element["total"]
            omitted = total - len(summaries)
            content.update(kind="area", rect=area, elements=summaries, omitted=omitted)
            if not path:
                content["container_source"] = "source unknown"
                fallback = next((loc for loc in locations if loc), None)
                if not fallback and omitted and factory:
                    fallback = await self._unlisted_location(area, scroll, element, root, new_resolver)
                if fallback:
                    # Only change the source. The badge and both crops still use the container.
                    path, line, status = fallback
                    content["file"] = path
            if self._generation != current:
                raise ValueError
            # Match element chip names without copying page text or attributes
            # out of the fence. The chip names fewer elements than the attachment.
            names = [child["tag"].capitalize() for child in summaries[:3]]
            detail = f"Inside {tag.capitalize()}: " + (", ".join(names) or "no visible elements")
            if total > len(names):
                detail += f" +{total - len(names)}"
        marker = boundaries.Marker(secrets.token_hex(16), "preview")
        try:
            # The locator key goes back into the page. Keep it independent of
            # the nonce that fences the attachment in the operator's message.
            target, = _locate_items([{**cursor, "key": secrets.token_hex(16)}])
            if area:
                # Anchor the drag in page CSS pixels, independent of later scrolls.
                sx, sy = scroll
                target["rect"] = [area[0] + sx, area[1] + sy, area[2] + sx, area[3] + sy]
        except ValueError:
            target = None  # A malformed cursor must not discard the attachment.
        number = await asyncio.to_thread(self.manager.number_pick, server, marker.nonce, target)
        result = {"t": "pick", "number": number, "line": line, "cursor": cursor,
                  "line_status": status, "reloaded": reloaded, "screenshot": screenshot,
                  "untrusted": boundaries.wrap(json.dumps(content), marker)}
        if area:
            prefix = "~" if status == "approximate" else ""
            label = f"{Path(path).name}:{prefix}{line}" if path and line else "source unknown"
            result.update(kind="area", label=f"Area · {label}", detail=detail, omitted=omitted, rect=area)
        if reloaded and original_handle and cursor["handle"] != original_handle:
            result["original_handle"] = original_handle  # a second click still drops the pre-reload pick
        if screenshot is None:
            result["screenshot_error"] = "Picture missing: the screenshot could not be taken"
        else:
            # Chrome can paint again (e.g. the display woke): let pre-edit captures resume.
            server.capture_unavailable = False
        return result


from .pick_next import NextResolver, mapped_sources  # noqa: E402  (imports this module's contract)

_RESOLVERS["next"] = NextResolver
