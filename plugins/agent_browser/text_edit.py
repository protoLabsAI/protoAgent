"""Preview text edit (ADR 0112 Workspace Preview): save ONE source literal from a picked
element, with one undo.

The unit is a TEXT RUN: one DOM text node of the picked element, never the element's whole
text. ``<h1>To get started, edit the <code>page.tsx</code> file.</h1>`` has two runs
(``"To get started, edit the "`` and ``" file."``); ``<code>`` is its own element.

How a run maps to source, and why that is never a guess:

* The element is re-resolved through the pick machinery (``pick.Picker`` and the Vite /
  Next.js resolvers) to a project file and the line of its JSX opening tag. Only a line
  ``pick.verify_line`` calls ``exact`` or ``remapped`` counts. Next.js **server
  components** take the same path: React replays their host elements' creation stacks as
  ``rsc://React/Server/...`` frames, the dev server's original-stack-frames endpoint maps
  them to the ``.tsx`` file and line, and ``verify_line`` holds that line to the file as
  the page loaded it (unchanged since ``performance.timeOrigin``) and to the picked tag.
  When that can't be proven the line is ``approximate`` and every run is refused.
* Every element of that tag opening on that line is parsed (a small JSX reader below) into
  its children: JSX text, string-literal expressions (``{" "}``), host elements, and
  "wildcards" whose DOM output can't be known from source (``{name}``, ``{t("x")}``,
  ``{items.map(...)}``, ``<Component/>``). The element's live DOM child nodes are aligned
  against those children; a run is editable only when EVERY possible alignment puts it on
  the same single literal. A run a wildcard could produce, two literals it could be, or a
  line that holds two matching elements are refused with a plain reason.
* A JSX site rendered more than once on the page (a repeated component, a ``map``) is
  refused too: the page counts elements with the same React creation stack, because
  editing that one literal would change every copy.

Writes go through ``tools.code_workspace.save_document`` (revision-checked) and publish
``fs.changed`` with ``source="operator"`` like the Code pane's own save. The browser never
sends a path: the server finds the file again on every call.
"""

from __future__ import annotations

import asyncio
import html.entities
import json
import logging
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, Depends, HTTPException, Request

from . import browser_stream, pick, preflight, runtime
from .browser_panel import _require_preview_operator

log = logging.getLogger("protoagent.plugins.agent_browser")

_MAX_NODES = 512
_MAX_TEXT = 8192
_MAX_ELEMENTS_PER_LINE = 16
# Zero-width characters JSX compilers (tsc, oxc, esbuild) trim off the edges of JSX text.
_EDGE_INVISIBLE = frozenset("\u200b\u200c\u200d\u2060\u180e\ufeff")
# Keys that would name a file. The browser never chooses what is written.
_PATH_KEYS = frozenset({"path", "file", "filename", "files", "root", "project", "target"})


# ── the JSX reader ────────────────────────────────────────────────────────────

class _Fail(Exception):
    """The source can't be read here with certainty."""


@dataclass(frozen=True)
class Child:
    """One JSX child as React renders it into the parent's DOM.

    ``kind``: ``text`` (JSX text), ``literal`` (a string literal expression), ``element``
    (a host element: one DOM element), ``wild`` (any number of DOM nodes)."""
    kind: str
    value: str = ""
    core: tuple[int, int] = (0, 0)   # the bytes an edit replaces
    quote: str = ""                  # literal: the quote character
    lead: bool = False               # text: whitespace before the core is trimmed by JSX
    trail: bool = False              # text: whitespace after the core is trimmed by JSX
    unsure: str = ""                 # why this literal can't be mapped exactly
    tag: str = ""                    # element: tag name
    why: str = ""                    # wild: variable | data | translation | component | empty


_NAME = re.compile(r"[A-Za-z_$][\w$-]*(?:[.:][A-Za-z_$][\w$-]*)*")
_KEYWORDS_BEFORE_VALUE = frozenset({"return", "typeof", "case", "do", "else", "in", "of", "new", "delete",
                                    "void", "throw", "yield", "await", "instanceof", "default"})
_OPERATOR_BEFORE = frozenset("([{,;:?=&|!~+-*%^<>")
_ENTITY = re.compile(r"&(#[xX][0-9a-fA-F]{1,6}|#[0-9]{1,7}|[A-Za-z][A-Za-z0-9]{1,31});")
_TRANSLATION = re.compile(r"^(?:[\w$]+\s*\.\s*)*(?:t|tc|tx|translate|formatMessage|__|_t|\$t|i18n|gettext|_)\s*[(`]")
_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")


class _Reader:
    def __init__(self, src: str):
        self.s = src
        self.n = len(src)

    # -- JS: strings, templates, regexes, comments, nested JSX ---------------------
    def string(self, i: int) -> int:
        s, q = self.s, self.s[i]
        i += 1
        while i < self.n:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == q:
                return i + 1
            if c in "\r\n":
                raise _Fail
            i += 1
        raise _Fail

    def template(self, i: int) -> int:
        s = self.s
        i += 1
        while i < self.n:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "`":
                return i + 1
            if c == "$" and s.startswith("${", i):
                i = self.expression(i + 1)
                continue
            i += 1
        raise _Fail

    def regex(self, i: int) -> int:
        s = self.s
        i += 1
        klass = False
        while i < self.n:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c in "\r\n":
                raise _Fail
            if c == "[":
                klass = True
            elif c == "]":
                klass = False
            elif c == "/" and not klass:
                i += 1
                while i < self.n and (s[i].isalnum() or s[i] == "_"):
                    i += 1
                return i
            i += 1
        raise _Fail

    def comment(self, i: int) -> int | None:
        s = self.s
        if s.startswith("//", i):
            j = s.find("\n", i)
            return self.n if j < 0 else j
        if s.startswith("/*", i):
            j = s.find("*/", i + 2)
            if j < 0:
                raise _Fail
            return j + 2
        return None

    def expression(self, i: int) -> int:
        """``s[i] == "{"``: the index just past the matching ``}``."""
        s = self.s
        depth = 0
        prev = "("  # a value may start here
        while i < self.n:
            c = s[i]
            if c in " \t\r\n":
                i += 1
                continue
            j = self.comment(i)
            if j is not None:
                i = j
                continue
            if c in "\"'":
                i, prev = self.string(i), "a"
                continue
            if c == "`":
                i, prev = self.template(i), "a"
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            elif c == "/" and prev in _OPERATOR_BEFORE:
                i, prev = self.regex(i), "a"
                continue
            elif c == "<" and prev in _OPERATOR_BEFORE and i + 1 < self.n and (
                    s[i + 1] == ">" or s[i + 1].isalpha() or s[i + 1] in "_$"):
                try:
                    i = self.element(i)[0]
                    prev = "a"
                    continue
                except _Fail:
                    pass  # a less-than (or a generic) after all
            elif c.isalnum() or c in "_$":
                j = i
                while j < self.n and (s[j].isalnum() or s[j] in "_$"):
                    j += 1
                prev = "(" if s[i:j] in _KEYWORDS_BEFORE_VALUE else "a"
                i = j
                continue
            prev = c
            i += 1
        raise _Fail

    # -- JSX -----------------------------------------------------------------------
    def skip_space(self, i: int) -> int:
        while i < self.n:
            if self.s[i] in " \t\r\n":
                i += 1
                continue
            j = self.comment(i)
            if j is None:
                return i
            i = j
        raise _Fail

    def element(self, i: int) -> tuple[int, str, list]:
        """``s[i] == "<"``: (end index, tag name, children) of one JSX element."""
        s = self.s
        i += 1
        match = _NAME.match(s, i)
        name = match.group(0) if match else ""
        if not name and not s.startswith(">", i):
            raise _Fail
        i = match.end() if match else i
        while True:
            i = self.skip_space(i)
            if s.startswith("/>", i):
                return i + 2, name, []
            if s.startswith(">", i):
                i += 1
                break
            if not name:
                raise _Fail
            if s[i] == "{":
                i = self.expression(i)
                continue
            attr = re.compile(r"[^\s=/>{\"'`]+").match(s, i)
            if not attr:
                raise _Fail
            i = self.skip_space(attr.end())
            if s.startswith("=", i):
                i = self.skip_space(i + 1)
                if s[i] in "\"'":
                    j = s.find(s[i], i + 1)
                    if j < 0:
                        raise _Fail
                    i = j + 1
                elif s[i] == "{":
                    i = self.expression(i)
                elif s[i] == "<":
                    i = self.element(i)[0]
                else:
                    raise _Fail
        children: list[Child] = []
        while i < self.n:
            if s.startswith("</", i):
                j = self.skip_space(i + 2)
                close = _NAME.match(s, j)
                closing = close.group(0) if close else ""
                j = self.skip_space(close.end() if close else j)
                if closing != name or not s.startswith(">", j):
                    raise _Fail
                return j + 1, name, children
            if s[i] == "{":
                j = self.expression(i)
                children.append(self.container(i, j))
                i = j
            elif s[i] == "<":
                j, tag, inner = self.element(i)
                if tag in ("", "Fragment", "React.Fragment"):
                    children.extend(inner)  # a fragment's children land in this parent
                elif tag[0].islower() and "." not in tag and ":" not in tag:
                    children.append(Child("element", tag=tag))
                else:
                    children.append(Child("wild", why="component", tag=tag))
                i = j
            else:
                j = i
                while j < self.n and s[j] not in "{<":
                    j += 1
                text = _jsx_text(s, i, j)
                if text is not None:
                    children.append(text)
                i = j
        raise _Fail

    def container(self, start: int, end: int) -> Child:
        """One ``{...}`` child."""
        s = self.s
        i = self.skip_space(start + 1)
        if i == end - 1:
            return Child("wild", why="empty")  # {/* comment */} renders nothing
        stop = end - 1
        last = stop
        while last > i and s[last - 1] in " \t\r\n":
            last -= 1
        if s[i] in "\"'`":
            try:
                j = self.template(i) if s[i] == "`" else self.string(i)
            except _Fail:
                j = -1
            if j > 0 and self.skip_space(j) == stop:
                body = s[i + 1:j - 1]
                if s[i] == "`" and re.search(r"(?<!\\)(?:\\\\)*\$\{", body):
                    return Child("wild", why="data")
                try:
                    value = _js_unescape(body, template=s[i] == "`")
                except _Fail:
                    return Child("literal", core=(i + 1, j - 1), quote=s[i],
                                 unsure="It uses an escape this editor can't read back exactly.")
                if not value:
                    return Child("wild", why="empty")
                return Child("literal", value=value, core=(i + 1, j - 1), quote=s[i])
        code = s[i:last]
        if _TRANSLATION.match(code):
            return Child("wild", why="translation")
        if _IDENT.match(code):
            return Child("wild", why="variable")
        return Child("wild", why="data")


def _jsx_text(s: str, start: int, end: int) -> Child | None:
    """JSX text as React receives it (Babel's ``cleanJSXElementLiteralChild``): tabs become
    spaces, each line loses leading spaces unless first and trailing spaces unless last,
    blank lines vanish and the rest join with one space. None when nothing renders."""
    raw = s[start:end]
    spans = []   # (abs start, abs end) of each line's contributing text
    pos = 0
    lines = re.split(r"(\r\n|\n|\r)", raw)
    texts, seps = lines[0::2], lines[1::2]
    for k, line in enumerate(texts):
        a, b = 0, len(line)
        if k:
            while a < b and line[a] in " \t":
                a += 1
        if k < len(texts) - 1:
            while b > a and line[b - 1] in " \t":
                b -= 1
        if b > a:
            spans.append((start + pos + a, start + pos + b))
        pos += len(line) + (len(seps[k]) if k < len(seps) else 0)
    if not spans:
        return None
    value = " ".join(s[a:b].replace("\t", " ") for a, b in spans)
    core = (spans[0][0], spans[-1][1])
    unsure = ""
    if "\t" in s[core[0]:core[1]] or any(c.isspace() and c not in " \t\r\n" for c in raw):
        unsure = "Its spacing is read differently by different JSX compilers."
    decoded, odd = _decode_entities(value)
    if odd:
        unsure = "It spells line breaks or spaces as HTML entities."
    elif decoded and (decoded[0] in _EDGE_INVISIBLE or decoded[-1] in _EDGE_INVISIBLE):
        unsure = "It starts or ends with an invisible character that JSX compilers may drop."
    return Child("text", value=decoded, core=core, lead=core[0] > start, trail=core[1] < end, unsure=unsure)


def _decode_entities(text: str) -> tuple[str, bool]:
    odd = False

    def one(m):
        nonlocal odd
        body = m.group(1)
        if body[0] == "#":
            try:
                code = int(body[2:], 16) if body[1] in "xX" else int(body[1:])
                char = chr(code)
            except (ValueError, OverflowError):
                return m.group(0)
        else:
            char = html.entities.html5.get(body + ";")
            if char is None:
                return m.group(0)
        if char in " \t\r\n":
            odd = True
        return char

    return _ENTITY.sub(one, text), odd


_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v"}


def _js_unescape(body: str, *, template: bool = False) -> str:
    out = []
    i, n = 0, len(body)
    if template:
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        n = len(body)
    while i < n:
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= n:
            raise _Fail
        e = body[i + 1]
        i += 2
        if e in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[e])
        elif e == "0" and not (i < n and body[i].isdigit()):
            out.append("\0")
        elif e in "0123456789":
            raise _Fail  # legacy octal
        elif e == "x":
            if not re.fullmatch(r"[0-9a-fA-F]{2}", body[i:i + 2]):
                raise _Fail
            out.append(chr(int(body[i:i + 2], 16)))
            i += 2
        elif e == "u":
            if body.startswith("{", i):
                j = body.find("}", i)
                if j < 0 or not re.fullmatch(r"[0-9a-fA-F]{1,6}", body[i + 1:j]):
                    raise _Fail
                out.append(chr(int(body[i + 1:j], 16)))
                i = j + 1
            else:
                if not re.fullmatch(r"[0-9a-fA-F]{4}", body[i:i + 4]):
                    raise _Fail
                out.append(chr(int(body[i:i + 4], 16)))
                i += 4
        elif e == "\r":
            if body.startswith("\n", i):
                i += 1
        elif e in "\n\u2028\u2029":
            pass  # line continuation
        else:
            out.append(e)
    try:
        return "".join(out).encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError as exc:
        raise _Fail from exc


# ── aligning the DOM with the source ──────────────────────────────────────────

@dataclass
class Run:
    index: int
    text: str                    # the DOM text node
    editable: bool = False
    code: str = ""               # why not, as a short code
    reason: str = ""
    child: Child | None = None
    raw: str = ""

    def public(self) -> dict:
        out = {"index": self.index, "editable": self.editable,
               "text": self.child.value if self.editable and self.child else self.text}
        if not self.editable:
            out.update(code=self.code, reason=self.reason)
        return out


_REASONS = {
    "variable": "This text comes from a variable, not a literal in the source.",
    "data": "This text comes from data or code, not a literal in the source.",
    "translation": "This text comes from a translation call; edit it in the translation files.",
    "component": "This text is rendered by another component; pick it inside that component.",
    "empty": "This text comes from code, not a literal in the source.",
    "space": "This is only the spacing between elements, not text to edit.",
    "ambiguous": "This text could be more than one place in the source, so it can't be saved from here.",
    "unmatched": "The page no longer matches this line of the source; reload the Preview and pick again.",
}


def _match(child: Child, node: dict) -> bool:
    if node.get("t") == "text":
        return child.kind in ("text", "literal") and child.value == node.get("text")
    return child.kind == "element" and child.tag.lower() == str(node.get("tag", "")).lower()


def _align(children: list[Child], nodes: list[dict]):
    """Every way the source children can produce the DOM nodes. Per text node: the literal
    children it can be, and the wildcard children that can produce it."""
    m, n = len(children), len(nodes)
    fwd = [[False] * (n + 1) for _ in range(m + 1)]
    fwd[0][0] = True
    for j, child in enumerate(children):
        for k in range(n + 1):
            if not fwd[j][k]:
                continue
            if child.kind == "wild":
                for k2 in range(k, n + 1):
                    fwd[j + 1][k2] = True
            elif k < n and _match(child, nodes[k]):
                fwd[j + 1][k + 1] = True
    if not fwd[m][n]:
        return None
    back = [[False] * (n + 1) for _ in range(m + 1)]
    back[m][n] = True
    for j in range(m - 1, -1, -1):
        child = children[j]
        for k in range(n, -1, -1):
            if child.kind == "wild":
                back[j][k] = any(back[j + 1][k2] for k2 in range(k, n + 1))
            else:
                back[j][k] = k < n and _match(child, nodes[k]) and back[j + 1][k + 1]
    literals: dict[int, set[int]] = {}
    wilds: dict[int, list[str]] = {}
    for k in range(n):
        for j, child in enumerate(children):
            if child.kind == "wild":
                if any(fwd[j][a] and any(back[j + 1][b] for b in range(k + 1, n + 1)) for a in range(k + 1)):
                    wilds.setdefault(k, []).append(child.why)
            elif fwd[j][k] and _match(child, nodes[k]) and back[j + 1][k + 1]:
                literals.setdefault(k, set()).add(j)
    return literals, wilds


def elements_on_line(src: str, line: int, tag: str) -> list[list[Child]]:
    """The children of every ``<tag`` element opening on ``line`` (1-based) that parses."""
    lines = src.split("\n")
    if not 1 <= line <= len(lines) or not re.fullmatch(r"[\w$.:-]+", tag or ""):
        return []
    offset = sum(len(row) + 1 for row in lines[:line - 1])
    reader = _Reader(src)
    found = []
    for m in re.finditer(r"<" + re.escape(tag) + r"(?=[\s/>])", lines[line - 1], flags=re.IGNORECASE):
        if len(found) >= _MAX_ELEMENTS_PER_LINE:
            break
        try:
            found.append(reader.element(offset + m.start())[2])
        except (_Fail, IndexError, RecursionError):
            continue
    return found


def analyze(src: str, line: int, tag: str, nodes: list[dict]) -> list[Run]:
    """The element's DOM text runs, each tied to exactly one literal or refused."""
    nodes = [node for node in nodes if node.get("t") in ("text", "el")]
    runs = [Run(index, str(node.get("text", ""))) for index, node in
            enumerate(node for node in nodes if node.get("t") == "text")]
    positions = [k for k, node in enumerate(nodes) if node.get("t") == "text"]
    aligned = []
    for children in elements_on_line(src, line, tag):
        result = _align(children, nodes)
        if result is not None:
            aligned.append((children, result))
    for run, k in zip(runs, positions):
        literals = [children[j] for children, (lits, _) in aligned for j in sorted(lits.get(k, ()))]
        whys = [why for _, (_, wilds) in aligned for why in wilds.get(k, ())]
        if not aligned:
            run.code = "unmatched"
        elif len(literals) == 1 and not whys:
            run.child = literals[0]
            if run.child.unsure:
                run.code, run.reason = "unsure", run.child.unsure
            else:
                run.editable = True
                run.raw = src[run.child.core[0]:run.child.core[1]]
        elif literals:
            run.code = "ambiguous"
        else:
            run.code = next((w for w in whys if w != "empty"), whys[0] if whys else "unmatched")
        if blank(run.text):
            # A {" "} spacer or the whitespace between elements: nothing to edit, so Tab and
            # first_editable skip it, and it stays byte-identical.
            run.editable, run.code, run.reason = False, "space", ""
        if not run.editable and not run.reason:
            run.reason = _REASONS.get(run.code, _REASONS["unmatched"])
    return runs


def blank(text: str) -> bool:
    """Only whitespace (or nothing): spacing, not text."""
    return not text.strip()


# ── writing text as text ───────────────────────────────────────────────────────

_JSX_ENTITIES = {"{": "&#123;", "}": "&#125;", "<": "&lt;", ">": "&gt;", "&": "&amp;", "\ufffd": "&#xFFFD;"}


def js_string(text: str, quote: str) -> str:
    """``text`` as the body of a JS string literal in ``quote`` (", ' or `)."""
    out = []
    for i, c in enumerate(text):
        if c == "\\":
            out.append("\\\\")
        elif c == quote:
            out.append("\\" + c)
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c in "\u2028\u2029\ufffd":
            out.append(f"\\u{ord(c):04x}")
        elif quote == "`" and c == "$" and text[i + 1:i + 2] == "{":
            out.append("\\$")
        elif unicodedata.category(c) == "Cc":
            out.append(f"\\x{ord(c):02x}" if ord(c) < 256 else f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return "".join(out)


def _jsx_safe(child: Child, text: str) -> bool:
    """Can ``text`` stay JSX text in this position and render exactly as typed?"""
    if not text.strip(" "):
        return False  # whitespace-only JSX text is dropped by some compilers
    if any(c in "\t\r\n\u2028\u2029" or unicodedata.category(c) == "Cc" for c in text):
        return False
    if (child.lead and text[0] == " ") or (child.trail and text[-1] == " "):
        return False
    # Compilers trim zero-width characters (U+200B, U+FEFF, ...) off the edges of JSX text.
    if text[0] in _EDGE_INVISIBLE or text[-1] in _EDGE_INVISIBLE:
        return False
    # tsc's emitter reads a "//" or "/*" in JSX text after an element as a comment and drops it.
    return "//" not in text and "/*" not in text


def replacement(child: Child, text: str) -> str:
    """Source for ``text`` in place of the child's core: never code, only text."""
    if child.kind == "literal":
        return js_string(text, child.quote)
    if _jsx_safe(child, text):
        return "".join(_JSX_ENTITIES.get(c) or (f"&#x{ord(c):X};" if c.isspace() and c != " " else c)
                       for c in text)
    return '{"' + js_string(text, '"') + '"}'


def apply_edit(src: str, run: Run, text: str) -> str:
    a, b = run.child.core
    return src[:a] + replacement(run.child, text) + src[b:]


# ── locating the picked element ────────────────────────────────────────────────

@dataclass(frozen=True)
class Located:
    """The picked element as the page shows it now, and where its JSX is."""
    project: str
    root: Path
    path: str | None           # project-relative POSIX path
    line: int | None
    status: str                # exact | remapped | approximate | outside
    tag: str
    nodes: tuple = ()          # DOM child nodes: {"t": "text", "text"} | {"t": "el", "tag", "text"}
    copies: int = 1            # elements on the page created by the same JSX site
    extra: dict = field(default_factory=dict)


class Refusal(Exception):
    def __init__(self, status: int, code: str, reason: str, file: str | None = None):
        super().__init__(reason)
        self.status, self.code, self.reason, self.file = status, code, reason, file


class _Outside(Refusal):
    def __init__(self, located: Located):
        super().__init__(422, "outside", f"{located.path} is outside the project (a library, hidden or secret "
                                         "file), so it can't be edited from the Preview.", located.path)
        self.located = located


def outside(path: str) -> bool:
    """Not a project source this editor may touch."""
    from tools.code_workspace import hidden

    p = PurePosixPath(path)
    return (not path or p.is_absolute() or ".." in p.parts or "\\" in path or "node_modules" in p.parts
            or hidden(path))


# The element's child nodes in DOM order, and how many elements on the page share its
# React creation stack (one JSX site rendered N times). Comments (SSR text separators) skip.
_RUNS = """function(maxNodes, maxText) {
  const nodes = [];
  for (const n of this.childNodes) {
    if (nodes.length >= maxNodes) return {nodes, copies: 1, truncated: true};
    if (n.nodeType === 3) nodes.push({t: 'text', text: n.data.slice(0, maxText)});
    else if (n.nodeType === 1) nodes.push({t: 'el', tag: n.localName, text: (n.textContent || '').slice(0, 256)});
  }
  const fiber = e => e[Object.keys(e).find(k => k.startsWith('__reactFiber$'))];
  const norm = s => String(s || '').replace(/\\?\\d+(?=:\\d+:\\d+\\)?$)/gm, '');
  const mine = norm(fiber(this)?._debugStack?.stack);
  let copies = 1;
  if (mine) {
    copies = 0;
    for (const other of this.ownerDocument.getElementsByTagName(this.localName)) {
      if (norm(fiber(other)?._debugStack?.stack) === mine && ++copies > 99) break;
    }
  }
  return {nodes, copies: Math.max(copies, 1), truncated: false};
}"""


def _target(server, ref: dict) -> tuple[str | None, list | None, str | None]:
    nonce, handle = ref.get("nonce"), ref.get("handle")
    if isinstance(nonce, str) and nonce:
        target = server.pick_targets.get(nonce) if len(nonce) <= 64 else None
        if not target:
            raise Refusal(404, "gone", "That pick is from an earlier Preview run; pick the element again.")
        return target.get("handle"), target.get("path"), target.get("tag")
    if isinstance(handle, str) and 0 < len(handle) <= 64:
        return handle, None, None
    raise Refusal(400, "bad_request", "Send the picked element's handle or pick nonce.")


async def _ignore_frame(*_):
    return None


async def live_locate(cfg: dict, manager, ref: dict) -> Located:
    """Re-resolve the picked element on the running Preview page (its own CDP session)."""
    server = manager.server
    if not server or not server.running() or not server.url_seen.is_set():
        raise Refusal(409, "no_preview", "Start the Preview first.")
    handle, path, tag = _target(server, ref)
    binary = preflight.effective_binary(str(cfg.get("binary") or "agent-browser"))
    timeout = runtime.number(cfg, "timeout_s", 60.0, positive=True)
    env = runtime.cli_env(runtime.shared_session_name(), runtime.idle_timeout_ms(cfg, chat=False))
    page_ws, note = await asyncio.to_thread(browser_stream.resolve_page_target, binary, timeout, env=env)
    if not page_ws:
        raise Refusal(409, "no_page", note or "The Preview page is not open.")
    async with browser_stream.CDPStream(page_ws, _ignore_frame) as cdp:
        picker = pick.Picker(cdp, manager)
        try:
            server = await picker.prepare()
            root = Path(server.root).resolve()
            factory = pick._RESOLVERS.get(server.command.framework)
            resolver = factory(root, picker.maps, picker._origin) if factory else None
            element = None
            for attempt in ({"handle": handle}, {"path": path}):
                if not attempt.get("handle") and not attempt.get("path"):
                    continue
                try:
                    element = (await picker._inspect(-1, -1, **attempt))[0]
                except (ValueError, KeyError, RuntimeError):
                    continue
                if tag and element.get("tag") != tag:
                    element = None
                    continue
                break
            if element is None:
                raise Refusal(404, "gone", "That element is no longer on the page; pick it again.")
            source = await picker._resolve(resolver, element)
            if source is not None and outside(source.path):
                location = (source.path, source.line, "outside")
            else:
                location = await picker._location(root, source) or (None, None, "approximate")
            dom = await _dom_nodes(cdp, element["handle"])
        finally:
            try:
                await picker.disable()
            except Exception:  # noqa: BLE001 — the CDP session closes next anyway
                pass
    if dom.get("truncated"):
        location = (location[0], location[1], "approximate")
    return Located(server.project, root, location[0], location[1], location[2], str(element["tag"]),
                   tuple(dom.get("nodes") or ()), int(dom.get("copies") or 1))


async def _dom_nodes(cdp, handle: str) -> dict:
    obj = await cdp.call("Runtime.evaluate", expression=f"({pick._NAVIGATE})(...{json.dumps([None, None, handle])})")
    oid = obj["result"].get("objectId")
    if not oid:
        raise Refusal(404, "gone", "That element is no longer on the page; pick it again.")
    try:
        result = await cdp.call("Runtime.callFunctionOn", objectId=oid, functionDeclaration=_RUNS,
                                arguments=[{"value": _MAX_NODES}, {"value": _MAX_TEXT}], returnByValue=True)
    finally:
        await cdp.call("Runtime.releaseObject", objectId=oid)
    value = result["result"].get("value")
    return value if isinstance(value, dict) else {}


# ── the routes ─────────────────────────────────────────────────────────────────

def _publish(project: str, paths: list[str]) -> None:
    from graph.fs_changes import publish_fs_changed

    publish_fs_changed(project, paths, source="operator")


def _writable_root(project: str, root: Path, rel: str) -> None:
    from tools.fs_tools import live_project_registry

    proj = live_project_registry(create=False).get(project)
    if proj is None:
        raise Refusal(409, "no_project", f"The Preview's project is no longer registered; {rel} was not changed.", rel)
    if Path(proj.root).resolve() != root:
        raise Refusal(409, "no_project", f"The Preview's project moved; {rel} was not changed.", rel)
    if not proj.write:
        raise Refusal(403, "read_only", f"This project is read-only; {rel} was not changed.", rel)


def _read(root: Path, rel: str) -> tuple[str, str]:
    """(text, revision) of a fenced project file."""
    from tools.code_workspace import revision

    read = pick._read_project(root, rel)
    if read is None:
        raise Refusal(422, "unreadable", f"{rel} can't be read as project source.", rel)
    rev = revision(root / rel, read[0])
    if rev is None:
        raise Refusal(422, "unsupported", f"{rel} is too large or has mixed line endings for this editor.", rel)
    return read[0], rev


def _runs_for(located: Located, src: str) -> list[Run]:
    if located.status not in ("exact", "remapped") or not located.line:
        runs = analyze("", 1, "x", list(located.nodes))
        for run in runs:
            run.code, run.reason = "unmatched", (
                "The Preview can't tie this element to one line of the source yet; reload the Preview and pick again.")
        return runs
    runs = analyze(src, located.line, located.tag, list(located.nodes))
    if located.copies > 1:
        for run in runs:
            if run.editable:
                run.editable, run.code = False, "repeated"
                run.reason = (f"This text is rendered {located.copies} times on the page from one place in the "
                              "source (a repeated component), so editing it here would change every copy.")
    return runs


def _children(located: Located) -> list[dict]:
    out, index = [], 0
    for node in located.nodes:
        if node.get("t") == "text":
            out.append({"run": index})
            index += 1
        elif node.get("t") == "el":
            out.append({"element": str(node.get("tag", ""))[:100], "text": str(node.get("text", ""))[:256]})
    return out


@dataclass
class _Edit:
    project: str
    root: Path
    rel: str
    before: str
    after: str


def build_text_edit_router(cfg: dict | None, *, manager=None, locate=None) -> APIRouter:
    """``POST /preview/text-edit/{resolve,save,undo}`` — mount under ``/api/plugins/agent_browser``.

    ``locate(ref) -> Located`` is the seam tests replace; by default the live Preview page."""
    cfg = cfg or {}
    router = APIRouter(dependencies=[Depends(_require_preview_operator)])
    lock = threading.Lock()
    last: dict = {"edit": None}

    async def _locate(ref: dict) -> Located:
        if locate is not None:
            return await locate(ref)
        from . import preview

        try:
            return await live_locate(cfg, manager or preview.MANAGER, ref)
        except Refusal:
            raise
        except Exception as exc:  # noqa: BLE001 — CDP, socket or CLI trouble: nothing was written
            log.info("[agent_browser] text edit: locating the picked element failed", exc_info=True)
            raise Refusal(409, "no_page", "The Preview page couldn't be read; pick the element again.") from exc

    def _refuse(exc: Refusal, typed: str | None = None) -> HTTPException:
        detail = {"code": exc.code, "reason": exc.reason}
        if exc.file:
            detail["file"] = exc.file
        if typed is not None:
            detail["text"] = typed
        return HTTPException(status_code=exc.status, detail=detail)

    async def _body(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(400, detail={"code": "bad_request", "reason": "Expected a JSON object."}) from exc
        if not isinstance(body, dict):
            raise HTTPException(400, detail={"code": "bad_request", "reason": "Expected a JSON object."})
        if _PATH_KEYS & body.keys():
            raise HTTPException(400, detail={"code": "path_not_allowed",
                                             "reason": "The Preview finds the file itself; don't send a path."})
        return body

    def _run_index(body: dict) -> int | None:
        value = body.get("run", body.get("run_index"))
        if value is None:
            return None
        if type(value) is not int or not 0 <= value < _MAX_NODES:
            raise HTTPException(400, detail={"code": "bad_request", "reason": "run must be a run index."})
        return value

    async def _where(body: dict) -> tuple[Located, str]:
        located = await _locate(body)
        if located.path is None:
            return located, ""
        if located.status == "outside" or outside(located.path):
            raise _Outside(located)
        return located, located.path

    def _dirty_files(body: dict) -> list[str]:
        """The Code pane's unsaved drafts, as sent by the console (a list of workspace paths)."""
        dirty = body.get("dirty_files") or []
        if not isinstance(dirty, list) or not all(isinstance(p, str) for p in dirty) or len(dirty) > 1024:
            raise HTTPException(400, detail={"code": "bad_request", "reason": "dirty_files must be a list of paths."})
        return dirty

    def _is_dirty(rel: str, dirty: list[str]) -> bool:
        return any(PurePosixPath(p.replace("\\", "/")).as_posix().removeprefix("./") == rel for p in dirty)

    @router.post("/preview/text-edit/resolve")
    async def _resolve(request: Request):
        body = await _body(request)
        wanted = _run_index(body)
        try:
            located, rel = await _where(body)
            src, rev = await asyncio.to_thread(_read, located.root, rel) if rel else ("", None)
        except _Outside as exc:
            runs = analyze("", 1, "x", list(exc.located.nodes))
            for run in runs:
                run.code, run.reason = exc.code, exc.reason
            return {"file": exc.file, "line": None, "line_status": "outside", "revision": None,
                    "tag": exc.located.tag, "runs": [run.public() for run in runs],
                    "children": _children(exc.located), "first_editable": None}
        except Refusal as exc:
            raise _refuse(exc) from exc
        runs = _runs_for(located, src)
        if wanted is not None and wanted >= len(runs):
            raise HTTPException(404, detail={"code": "no_run", "reason": "That text run is no longer there."})
        return {"file": rel or None, "line": located.line, "line_status": located.status, "revision": rev,
                "tag": located.tag, "runs": [run.public() for run in runs],
                "children": _children(located),
                "first_editable": next((run.index for run in runs if run.editable), None)}

    @router.post("/preview/text-edit/save")
    async def _save(request: Request):
        body = await _body(request)
        index = _run_index(body)
        new, expected, base = body.get("new_text"), body.get("expected_text"), body.get("revision")
        if index is None or not isinstance(new, str) or not isinstance(expected, str) or not isinstance(base, str):
            raise HTTPException(400, detail={"code": "bad_request",
                                             "reason": "Send run, expected_text, new_text and the resolve revision."})
        dirty = _dirty_files(body)
        try:
            new.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise HTTPException(400, detail={"code": "bad_request", "reason": "The text isn't valid Unicode.",
                                             "text": new}) from exc
        if blank(new) and new:
            raise HTTPException(422, detail={"code": "space", "text": new, "reason": (
                "Type some text, not only spaces; to change the spacing, edit the file in the Code pane.")})
        if not new or len(new) > _MAX_TEXT:
            raise HTTPException(422, detail={"code": "empty" if not new else "too_long", "text": new, "reason": (
                "Type some text; to remove this text entirely, edit the file in the Code pane." if not new
                else "That text is too long to save from the Preview.")})
        try:
            located, rel = await _where(body)
            if not rel:
                raise Refusal(422, "unmatched", _REASONS["unmatched"])
            return await asyncio.to_thread(_save_sync, located, rel, index, expected, new, base, dirty)
        except Refusal as exc:
            raise _refuse(exc, new) from exc

    def _save_sync(located: Located, rel: str, index: int, expected: str, new: str, base: str, dirty: list[str]):
        from tools.code_workspace import WorkspaceError, save_document

        root = located.root
        _writable_root(located.project, root, rel)
        src, rev = _read(root, rel)
        if rev != base:
            raise Refusal(409, "conflict", f"{rel} changed on disk since you started editing; your text was "
                                           "not saved. Reload the Preview and try again.", rel)
        if _is_dirty(rel, dirty):
            raise Refusal(409, "dirty", f"{rel} has unsaved changes in the Code pane; save or discard them "
                                        "first. Your text was not saved.", rel)
        runs = _runs_for(located, src)
        if index >= len(runs):
            raise Refusal(409, "conflict", f"That text run is no longer in {rel}; your text was not saved.", rel)
        run = runs[index]
        if not run.editable:
            raise Refusal(422, run.code or "unmatched", run.reason, rel)
        if run.child.value != expected:
            raise Refusal(409, "conflict", f"The text in {rel} no longer matches what you edited; your text "
                                           "was not saved.", rel)
        updated = apply_edit(src, run, new)
        # Read it back the way the page will: the same run, now the typed text, from the same place.
        nodes = list(located.nodes)
        k = [i for i, node in enumerate(nodes) if node.get("t") == "text"][index]
        nodes[k] = {**nodes[k], "text": new}
        check = analyze(updated, located.line, located.tag, nodes)
        start = run.child.core[0] + (0 if run.child.kind == "literal" or _jsx_safe(run.child, new) else 2)
        if not (index < len(check) and check[index].editable and check[index].child.value == new
                and check[index].child.core[0] == start):
            raise Refusal(422, "unsafe", f"This text can't be written into {rel} safely; edit it in the Code pane.", rel)
        try:
            token = save_document(root, root / rel, updated, rev)
        except WorkspaceError as exc:
            if exc.status == 409:
                raise Refusal(409, "conflict", f"{rel} changed on disk while saving; your text was not saved.",
                              rel) from exc
            raise Refusal(exc.status, exc.code, f"{rel}: {exc}", rel) from exc
        with lock:
            last["edit"] = _Edit(located.project, root, rel, src, updated)
        _publish(located.project, [rel])
        return {"file": rel, "line": located.line, "revision": token,
                "run": {"index": index, "editable": True, "text": new}, "undo": True}

    @router.post("/preview/text-edit/undo")
    async def _undo(request: Request):
        # The body is optional: none (or an empty one) means the Code pane has no drafts.
        body = await _body(request) if (await request.body()).strip() else {}
        dirty = _dirty_files(body)
        try:
            return await asyncio.to_thread(_undo_sync, dirty)
        except Refusal as exc:
            raise _refuse(exc) from exc

    def _undo_sync(dirty: list[str] | None = None):
        from tools.code_workspace import WorkspaceError, save_document

        with lock:
            edit: _Edit | None = last["edit"]
        if edit is None:
            raise Refusal(409, "nothing", "There is no Preview text edit to undo.")
        if dirty and _is_dirty(edit.rel, dirty):
            raise Refusal(409, "dirty", f"{edit.rel} has unsaved changes in the Code pane; save or discard them "
                                        "first. Nothing was restored.", edit.rel)
        _writable_root(edit.project, edit.root, edit.rel)
        src, rev = _read(edit.root, edit.rel)
        if src != edit.after:
            raise Refusal(409, "conflict", f"{edit.rel} changed after the edit, so it can't be undone from the "
                                           "Preview.", edit.rel)
        try:
            token = save_document(edit.root, edit.root / edit.rel, edit.before, rev)
        except WorkspaceError as exc:
            raise Refusal(409 if exc.status == 409 else exc.status, "conflict",
                          f"{edit.rel} changed while undoing; nothing was restored.", edit.rel) from exc
        with lock:
            if last["edit"] is edit:
                last["edit"] = None
        _publish(edit.project, [edit.rel])
        return {"file": edit.rel, "revision": token, "undone": True}

    return router
