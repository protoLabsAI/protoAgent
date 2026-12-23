"""Preview text edit (plugins/agent_browser/text_edit.py): one source literal per save, one undo.

The routes run against real fixture apps (tests/fixtures/text-edit/) copied to a temp
project. The live page is replaced by a fake ``locate`` that reports what the browser would:
the picked element's file, line and tag (as the pick resolvers report them) and its DOM
child nodes in order. Nothing here starts a dev server or a browser.
"""

import importlib
import json
import random
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2a_impl import auth
from graph.plugins.host import HOST
from graph.plugins.testkit import load_plugin

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "text-edit"
pkg = load_plugin(REPO / "plugins" / "agent_browser", "agent_browser_text_edit")
text_edit = importlib.import_module(f"{pkg.__name__}.text_edit")
API = "/api/plugins/agent_browser/preview/text-edit"

HEADING = "To get started, edit the "


def T(text):
    return {"t": "text", "text": text}


def E(tag, text=""):
    return {"t": "el", "tag": tag, "text": text}


def line_of(path: Path, needle: str) -> int:
    return next(n for n, row in enumerate(path.read_text(encoding="utf-8").split("\n"), 1) if needle in row)


class Page:
    """What the running Preview reports for each picked element (by handle)."""

    def __init__(self, root: Path):
        self.root = root
        self.elements: dict[str, dict] = {}

    def pick(self, handle, rel, needle, tag, nodes, *, copies=1, status="exact"):
        line = line_of(self.root / rel, needle) if needle else None
        self.elements[handle] = {"path": rel, "line": line, "tag": tag, "nodes": list(nodes),
                                 "copies": copies, "status": status}
        return handle

    def set_run(self, handle, index, text):
        """The page after HMR: the run now shows the saved text."""
        nodes = self.elements[handle]["nodes"]
        k = [i for i, node in enumerate(nodes) if node["t"] == "text"][index]
        nodes[k] = T(text)

    async def locate(self, ref):
        element = self.elements[ref["handle"]]
        return text_edit.Located("app", self.root, element["path"], element["line"], element["status"],
                                 element["tag"], tuple(element["nodes"]), element["copies"])


@pytest.fixture
def rig(tmp_path, monkeypatch):
    def make(fixture: str):
        root = (tmp_path / "app").resolve()
        shutil.copytree(FIXTURES / fixture, root)
        projects = [{"name": "app", "path": str(root), "write": True}]
        cfg = SimpleNamespace(filesystem_enabled=True, filesystem_projects=projects)
        monkeypatch.setattr(HOST, "config", lambda: cfg)
        published = []
        monkeypatch.setattr(text_edit, "_publish", lambda project, paths: published.append((project, paths)))
        page = Page(root)
        app = FastAPI()
        app.include_router(text_edit.build_text_edit_router({}, locate=page.locate),
                           prefix="/api/plugins/agent_browser")
        auth.install(app, bearer_token="console", federation_token="peer", fleet_token="fleet",
                     api_key="", allowed_origins_raw="")
        client = TestClient(app, headers={"Authorization": "Bearer console"})
        return SimpleNamespace(client=client, root=root, page=page, published=published, projects=projects)

    return make


def resolve(r, handle, **extra):
    response = r.client.post(API + "/resolve", json={"handle": handle, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def save(r, handle, run, new, *, expected=None, revision=None, dirty=None, **extra):
    shown = resolve(r, handle) if expected is None or revision is None else None
    body = {"handle": handle, "run": run, "new_text": new,
            "expected_text": expected if expected is not None else shown["runs"][run]["text"],
            "revision": revision if revision is not None else shown["revision"], **extra}
    if dirty is not None:
        body["dirty_files"] = dirty
    return r.client.post(API + "/save", json=body)


def next_heading(r):
    return r.page.pick("h1", "app/page.tsx", "<h1", "h1", [T(HEADING), E("code", "page.tsx"), T(" file.")])


# ── the TypeScript compiler as an independent reader (skipped without node + typescript) ──

_TS = REPO / "node_modules" / "typescript"
_NODE = shutil.which("node")
_RENDER = r"""
const ts = require(process.argv[1]);
const line = Number(process.argv[2]), tag = process.argv[3];
const src = require('fs').readFileSync(0, 'utf8');
const sf = ts.createSourceFile('x.tsx', src, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let found = null;
(function walk(n) {
  if (found) return;
  if (ts.isJsxElement(n) && n.openingElement.tagName.getText(sf) === tag &&
      sf.getLineAndCharacterOfPosition(n.getStart(sf)).line + 1 === line) { found = n; return; }
  ts.forEachChild(n, walk);
})(sf);
const code = ts.transpileModule('module.exports = (' + found.getText(sf) + ');', {compilerOptions:
  {jsx: ts.JsxEmit.React, jsxFactory: 'h', module: ts.ModuleKind.CommonJS}}).outputText;
const h = (t, p, ...c) => ({tag: t, children: c});
const out = new Function('module', 'h', code + '; return module.exports;')({}, h);
process.stdout.write(JSON.stringify(out.children.map(c => typeof c === 'string' ? c : {tag: c.tag})));
"""


def ts_children(path: Path, line: int, tag: str):
    """The element's children as the TypeScript compiler emits them, or None when unavailable."""
    if not _NODE or not (_TS / "package.json").exists():
        return None
    done = subprocess.run([_NODE, "-e", _RENDER, str(_TS), str(line), tag], input=path.read_bytes(),
                          capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr.decode()
    return json.loads(done.stdout)


# ── r1: a literal heading in each fixture; the rest of the file byte-identical ──

def test_vite_literal_heading_changes_only_that_literal(rig):
    r = rig("vite-react")
    path = r.root / "src/App.tsx"
    before = path.read_bytes()
    r.page.pick("h1", "src/App.tsx", "<h1>", "h1", [T("Vite + React")])
    shown = resolve(r, "h1")
    assert shown["file"] == "src/App.tsx" and shown["first_editable"] == 0
    assert shown["runs"] == [{"index": 0, "editable": True, "text": "Vite + React"}]
    response = save(r, "h1", 0, "Hello & welcome")
    assert response.status_code == 200, response.text
    assert path.read_bytes() == before.replace(b"<h1>Vite + React</h1>", b"<h1>Hello &amp; welcome</h1>")
    assert r.published == [("app", ["src/App.tsx"])]
    assert response.json()["undo"] is True and response.json()["file"] == "src/App.tsx"


def test_next_client_component_heading_changes_only_that_literal(rig):
    r = rig("next-app")
    path = r.root / "app/counter.tsx"
    before = path.read_bytes()
    r.page.pick("h2", "app/counter.tsx", "<h2", "h2", [T("Try the counter")])
    assert save(r, "h2", 0, "Count with me").status_code == 200
    assert path.read_bytes() == before.replace(b">Try the counter<", b">Count with me<")


def test_next_client_component_runs_around_a_variable(rig):
    r = rig("next-app")
    r.page.pick("btn", "app/counter.tsx", "<button", "button", [T("Clicked "), T("0"), T(" times")])
    runs = resolve(r, "btn")["runs"]
    assert [run["editable"] for run in runs] == [True, False, True]
    assert runs[1]["code"] == "variable"
    path = r.root / "app/counter.tsx"
    before = path.read_bytes()
    assert save(r, "btn", 2, " clicks").status_code == 200
    assert path.read_bytes() == before.replace(b"{count} times", b"{count} clicks")


# ── r2: mixed children on the Next.js starter heading (a server component) ──

def test_starter_heading_lists_runs_with_code_as_its_own_element(rig):
    r = rig("next-app")
    next_heading(r)
    shown = resolve(r, "h1")
    assert shown["file"] == "app/page.tsx" and shown["line"] == line_of(r.root / "app/page.tsx", "<h1")
    assert shown["runs"] == [{"index": 0, "editable": True, "text": HEADING},
                             {"index": 1, "editable": True, "text": " file."}]
    assert shown["children"] == [{"run": 0}, {"element": "code", "text": "page.tsx"}, {"run": 1}]
    assert all("page.tsx" not in run["text"] for run in shown["runs"])
    assert shown["first_editable"] == 0 and shown["revision"]


def test_starter_heading_first_then_last_run_each_change_only_that_run(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    original = path.read_text(encoding="utf-8")
    next_heading(r)
    assert save(r, "h1", 0, "Start by editing ").status_code == 200
    after_first = path.read_text(encoding="utf-8")
    assert after_first == original.replace(
        "            To get started, edit the <code>page.tsx</code> file.\n",
        "            Start by editing <code>page.tsx</code> file.\n")
    r.page.set_run("h1", 0, "Start by editing ")
    assert save(r, "h1", 1, " now.").status_code == 200
    assert path.read_text(encoding="utf-8") == after_first.replace("<code>page.tsx</code> file.\n", "<code>page.tsx</code> now.\n")
    assert r.published == [("app", ["app/page.tsx"])] * 2


def test_starter_paragraph_spacers_stay_byte_identical(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_text(encoding="utf-8")
    r.page.pick("p", "app/page.tsx", "<p className", "p", [
        T("Looking for a starting point or more instructions? Head over to"), T(" "), E("a", "Templates"),
        T(" "), T("or the"), T(" "), E("a", "Learning"), T(" "), T("center.")])
    shown = resolve(r, "p")
    runs = shown["runs"]
    assert [run["text"] for run in runs] == [
        "Looking for a starting point or more instructions? Head over to", " ", " ", "or the", " ", " ", "center."]
    assert shown["first_editable"] == 0
    assert save(r, "p", 3, "or visit the").status_code == 200
    assert path.read_text(encoding="utf-8") == before.replace('            or the{" "}\n', '            or visit the{" "}\n')
    assert path.read_text(encoding="utf-8").count('{" "}') == before.count('{" "}') == 4


def test_a_whitespace_only_run_is_spacing_not_editable(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    r.page.pick("p", "app/page.tsx", "<p className", "p", [
        T("Looking for a starting point or more instructions? Head over to"), T(" "), E("a", "Templates"),
        T(" "), T("or the"), T(" "), E("a", "Learning"), T(" "), T("center.")])
    runs = resolve(r, "p")["runs"]
    # Tab / Shift+Tab walk the editable runs only: every {" "} spacer and the space after </a> are skipped.
    assert [run["index"] for run in runs if run["editable"]] == [0, 3, 6]
    for k in (1, 2, 4, 5):
        assert runs[k]["code"] == "space" and runs[k]["reason"] and runs[k]["text"] == " "
    response = save(r, "p", 1, "words", expected=" ", revision=resolve(r, "p")["revision"])
    assert response.status_code == 422 and response.json()["detail"]["code"] == "space"
    assert path.read_bytes() == before and r.published == []


def test_typing_only_spaces_is_refused_with_the_typed_text(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    response = save(r, "h1", 0, "   ")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "space" and response.json()["detail"]["text"] == "   "
    assert path.read_bytes() == before


# ── r3: any typed text reads back as the same rendered text; nothing else changes ──

_ALPHABET = list("abcXYZ019 {}<>&'\"\\`$\t\n\r/*=;:!?.,") + ["😀", "é", "\u00a0", "\u2028", "&amp;", "${x}", "\ufffd",
                                                           "\x00", "</code>", "{\" \"}", "  ", "\u200b", "\ufeff"]


def _typed(seed: int) -> str:
    rng = random.Random(seed)
    text = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 14)))
    return text if text.strip() else text + "x"  # only spaces is refused (its own test)


_EDGES = [" leading", "trailing ", " both ", "line\nbreak", "{braces} <tags> & 'q' \"qq\" \\ 😀", "\\n not a newline",
          "&lt; stays literal", "tab\there", "${notATemplate}", "`back`ticks`",
          # zero-width characters at the edges: tsc / oxc / esbuild trim them off JSX text
          "\u200bstarts invisible", "ends invisible\u200b", "\ufeffbom\ufeff", "\u200b", "\ufeff", "a\u200bb",
          " \u200b spaced \ufeff "]


@pytest.mark.platform_sensitive  # compiles the saved JSX with node + typescript
@pytest.mark.parametrize("typed", _EDGES + [_typed(seed) for seed in range(40)])
@pytest.mark.parametrize("target", ["jsx-text-first", "jsx-text-last", "string-literal"])
def test_any_typed_text_reads_back_as_typed_and_nothing_else_changes(rig, typed, target):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_text(encoding="utf-8")
    if target == "string-literal":
        path = r.root / "app/counter.tsx"
        before = path.read_text(encoding="utf-8")
        handle, tag, needle = "hint", "p", 'className="hint"'
        index, old = 0, "Tap the button to count."
        r.page.pick(handle, "app/counter.tsx", needle, tag, [T("Tap the button to count.")])
    else:
        handle, tag, needle = "h1", "h1", "<h1"
        next_heading(r)
        index, old = (0, HEADING) if target == "jsx-text-first" else (1, " file.")
    line = line_of(path, needle)
    nodes = list(r.page.elements[handle]["nodes"])
    a, b = text_edit.analyze(before, line, tag, nodes)[index].child.core
    assert before[a:b] == old
    response = save(r, handle, index, typed)
    assert response.status_code == 200, response.text
    after = path.read_text(encoding="utf-8")
    # Only the literal's own bytes moved: everything before and after it is byte-identical.
    assert after.startswith(before[:a]) and after.endswith(before[b:]) and len(after) >= a + len(before) - b
    # Read back by parsing the saved source: the same run, editable, is exactly what was typed.
    r.page.set_run(handle, index, typed)
    shown = resolve(r, handle)
    assert shown["runs"][index] == {"index": index, "editable": True, "text": typed}
    assert [run["text"] for k, run in enumerate(shown["runs"]) if k != index] == [
        run["text"] for k, run in enumerate(resolve_runs_before(target)) if k != index]
    rendered = ts_children(path, line, tag)
    if rendered is not None:  # and as the TypeScript compiler emits it
        texts = [c for c in rendered if isinstance(c, str)]
        assert texts[index] == typed


def resolve_runs_before(target):
    if target == "string-literal":
        texts = ["Tap the button to count."]
    else:
        texts = [HEADING, " file."]
    return [{"text": text} for text in texts]


@pytest.mark.platform_sensitive  # runs node + typescript on the fixture
def test_typescript_reads_the_fixture_heading_as_the_page_does():
    rendered = ts_children(FIXTURES / "next-app/app/page.tsx",
                           line_of(FIXTURES / "next-app/app/page.tsx", "<h1"), "h1")
    if rendered is None:
        pytest.skip("node + typescript not installed")
    assert rendered == [HEADING, {"tag": "code"}, " file."]


# ── r4: refusals, one per case; each writes nothing ──

def _refused(r, handle, run, code, rel):
    path = r.root / rel
    before = path.read_bytes()
    shown = resolve(r, handle)
    assert shown["runs"][run]["editable"] is False
    assert shown["runs"][run]["code"] == code and shown["runs"][run]["reason"]
    response = save(r, handle, run, "Changed", expected=shown["runs"][run]["text"],
                    revision=shown["revision"] or "x")
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code and detail["reason"] and detail["text"] == "Changed"
    assert path.read_bytes() == before and r.published == []
    return detail


def test_refuses_a_run_from_data(rig):
    r = rig("vite-react")
    r.page.pick("li", "src/App.tsx", "<li key", "li", [T("Typed")], copies=2)
    _refused(r, "li", 0, "data", "src/App.tsx")


def test_refuses_a_run_from_a_variable(rig):
    r = rig("vite-react")
    r.page.pick("h2", "src/App.tsx", "<h2>", "h2", [T("Hello "), T("Vite")])
    assert resolve(r, "h2")["runs"][0]["editable"] is True
    _refused(r, "h2", 1, "variable", "src/App.tsx")


def test_refuses_a_run_from_a_translation_call(rig):
    r = rig("vite-react")
    r.page.pick("tag", "src/App.tsx", "tagline", "p", [T("Built with Vite")])
    assert "translation" in _refused(r, "tag", 0, "translation", "src/App.tsx")["reason"]


def test_refuses_a_repeated_component_whose_line_names_one_literal_for_every_copy(rig):
    r = rig("vite-react")
    r.page.pick("badge", "src/App.tsx", 'className="badge"', "span", [T("New")], copies=2)
    assert "2 times" in _refused(r, "badge", 0, "repeated", "src/App.tsx")["reason"]


def test_refuses_a_file_outside_the_project(rig):
    r = rig("next-app")
    module = r.root / "node_modules/next/dist/client/image.js"
    module.parent.mkdir(parents=True)
    module.write_text("export default function Image() {}\n", encoding="utf-8")
    before = module.read_bytes()
    r.page.elements["img"] = {"path": "node_modules/next/dist/client/image.js", "line": 1, "tag": "span",
                              "nodes": [T("Logo")], "copies": 1, "status": "outside"}
    shown = resolve(r, "img")
    assert shown["file"] == "node_modules/next/dist/client/image.js" and shown["revision"] is None
    assert shown["runs"] == [{"index": 0, "editable": False, "text": "Logo", "code": "outside",
                              "reason": shown["runs"][0]["reason"]}]
    assert "outside the project" in shown["runs"][0]["reason"]
    response = save(r, "img", 0, "Changed", expected="Logo", revision="x")
    assert response.status_code == 422 and response.json()["detail"]["code"] == "outside"
    assert response.json()["detail"]["file"] == "node_modules/next/dist/client/image.js"
    assert module.read_bytes() == before and r.published == []


@pytest.mark.parametrize("rel", [".env.local", ".git/config"])
def test_refuses_hidden_or_secret_files(rig, rel):
    r = rig("next-app")
    r.page.elements["x"] = {"path": rel, "line": 1, "tag": "p", "nodes": [T("Hi")], "copies": 1,
                            "status": "exact"}
    assert resolve(r, "x")["runs"][0]["code"] == "outside"


def test_refuses_every_run_when_the_line_is_only_approximate(rig):
    r = rig("next-app")
    r.page.pick("h1", "app/page.tsx", "<h1", "h1", [T(HEADING), E("code", "page.tsx"), T(" file.")],
                status="approximate")
    shown = resolve(r, "h1")
    assert [run["code"] for run in shown["runs"]] == ["unmatched", "unmatched"]
    assert shown["first_editable"] is None


def test_refuses_when_the_page_no_longer_matches_the_line(rig):
    r = rig("next-app")
    r.page.pick("h1", "app/page.tsx", "<h1", "h1", [T("Something else entirely")])
    assert resolve(r, "h1")["runs"][0]["code"] == "unmatched"


# ── r5: two identical literals the run could be ──

def test_refuses_an_ambiguous_match_and_writes_nothing(rig):
    r = rig("vite-react")
    r.page.pick("same", "src/App.tsx", "twice", "p", [T("Same")])
    _refused(r, "same", 0, "ambiguous", "src/App.tsx")


def test_reader_unit_cases():
    """Single quotes, templates, comments and nested JSX in expressions."""
    src = ("const a = 1;\n"
           "<div>{/* note */}{'it\\'s'}{`tick`} <b>{x > 1 ? <i>a</i> : 'b'}</b> {\"q\"}</div>\n")
    runs = text_edit.analyze(src, 2, "div", [T("it's"), T("tick"), T(" "), E("b"), T(" "), T("q")])
    assert [(run.editable, run.text) for run in runs] == [
        (True, "it's"), (True, "tick"), (False, " "), (False, " "), (True, "q")]
    assert {runs[2].code, runs[3].code} == {"space"}
    assert text_edit.replacement(runs[0].child, "don't \\ go") == "don\\'t \\\\ go"
    assert text_edit.replacement(runs[1].child, "${a} `b`\n") == "\\${a} \\`b\\`\\n"


# ── r6: stale file and dirty Code-pane draft ──

def test_a_file_changed_after_resolve_is_409_naming_the_file(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    next_heading(r)
    shown = resolve(r, "h1")
    path.write_text(path.read_text(encoding="utf-8") + "// edited elsewhere\n", encoding="utf-8")
    changed = path.read_bytes()
    response = save(r, "h1", 0, "My typed text", expected=HEADING, revision=shown["revision"])
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "conflict" and detail["file"] == "app/page.tsx"
    assert "app/page.tsx" in detail["reason"] and detail["text"] == "My typed text"
    assert path.read_bytes() == changed and r.published == []


def test_a_dirty_code_pane_draft_refuses_the_same_way(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    response = save(r, "h1", 0, "My typed text", dirty=["app/counter.tsx", "app/page.tsx"])
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "dirty" and detail["file"] == "app/page.tsx" and detail["text"] == "My typed text"
    assert path.read_bytes() == before and r.published == []
    assert save(r, "h1", 0, "My typed text", dirty=["app/counter.tsx"]).status_code == 200


def test_expected_text_that_no_longer_matches_is_409(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    response = save(r, "h1", 0, "New", expected="What I saw before")
    assert response.status_code == 409 and response.json()["detail"]["text"] == "New"
    assert path.read_bytes() == before


# ── r7: one undo; no path from the browser ──

def test_undo_restores_the_old_text_when_the_file_is_unchanged(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    assert save(r, "h1", 0, "Edit ").status_code == 200
    r.page.set_run("h1", 0, "Edit ")
    assert save(r, "h1", 1, " now.").status_code == 200
    after_first = before.replace(HEADING.encode() + b"<code>", b"Edit <code>")
    response = r.client.post(API + "/undo")
    assert response.status_code == 200 and response.json()["file"] == "app/page.tsx"
    assert path.read_bytes() == after_first  # only the latest edit is undone
    again = r.client.post(API + "/undo")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "nothing"
    assert path.read_bytes() == after_first
    assert r.published == [("app", ["app/page.tsx"])] * 3


def test_undo_refuses_naming_the_file_when_it_changed(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    next_heading(r)
    assert save(r, "h1", 0, "Edit ").status_code == 200
    path.write_text(path.read_text(encoding="utf-8").replace("center.", "centre."), encoding="utf-8")
    changed = path.read_bytes()
    response = r.client.post(API + "/undo")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["file"] == "app/page.tsx" and "app/page.tsx" in detail["reason"]
    assert path.read_bytes() == changed


def test_undo_refuses_while_the_code_pane_has_a_draft_of_the_file(rig):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    assert save(r, "h1", 0, "Edit ").status_code == 200
    saved = path.read_bytes()
    for draft in ("app/page.tsx", "./app/page.tsx", "app\\page.tsx"):
        response = r.client.post(API + "/undo", json={"dirty_files": ["app/counter.tsx", draft]})
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "dirty" and detail["file"] == "app/page.tsx"
        assert "app/page.tsx" in detail["reason"] and "Nothing was restored" in detail["reason"]
        assert path.read_bytes() == saved
    # The undo record survives: once the draft is resolved, undo restores the old text.
    response = r.client.post(API + "/undo", json={"dirty_files": []})
    assert response.status_code == 200 and response.json()["undone"] is True
    assert path.read_bytes() == before


@pytest.mark.parametrize("body", [None, {}, {"dirty_files": None}, {"dirty_files": ["app/counter.tsx"]}])
def test_undo_without_a_draft_of_the_file_restores_as_before(rig, body):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    assert save(r, "h1", 0, "Edit ").status_code == 200
    response = r.client.post(API + "/undo", json=body) if body is not None else r.client.post(API + "/undo")
    assert response.status_code == 200 and response.json()["file"] == "app/page.tsx"
    assert path.read_bytes() == before


@pytest.mark.parametrize("dirty", ["app/page.tsx", {"app/page.tsx": 1}, ["app/page.tsx", 3],
                                   ["x.tsx"] * 1025])
def test_undo_with_malformed_dirty_files_is_400(rig, dirty):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    next_heading(r)
    assert save(r, "h1", 0, "Edit ").status_code == 200
    saved = path.read_bytes()
    response = r.client.post(API + "/undo", json={"dirty_files": dirty})
    assert response.status_code == 400
    assert response.json()["detail"] == {"code": "bad_request", "reason": "dirty_files must be a list of paths."}
    assert path.read_bytes() == saved
    assert r.client.post(API + "/undo", content=b"[1]").status_code == 400  # not a JSON object


@pytest.mark.parametrize("key", ["path", "file", "root", "project"])
def test_a_save_that_carries_a_path_is_refused(rig, key):
    r = rig("next-app")
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    response = save(r, "h1", 0, "Hijack", **{key: "app/counter.tsx"})
    assert response.status_code == 400 and response.json()["detail"]["code"] == "path_not_allowed"
    assert path.read_bytes() == before and (r.root / "app/counter.tsx").read_bytes() == (
        FIXTURES / "next-app/app/counter.tsx").read_bytes()
    assert r.published == []


def test_a_read_only_project_refuses(rig):
    r = rig("next-app")
    r.projects[0]["write"] = False
    path = r.root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    response = save(r, "h1", 0, "New")
    assert response.status_code == 403 and response.json()["detail"]["code"] == "read_only"
    assert path.read_bytes() == before


def test_routes_need_a_direct_operator(rig):
    r = rig("next-app")
    next_heading(r)
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer fleet"}):
        assert r.client.post(API + "/resolve", json={"handle": "h1"}, headers=headers).status_code in (401, 403)
        assert r.client.post(API + "/undo", headers=headers).status_code in (401, 403)


def test_empty_text_is_refused_with_the_typed_text(rig):
    r = rig("next-app")
    next_heading(r)
    response = save(r, "h1", 0, "")
    assert response.status_code == 422 and response.json()["detail"]["code"] == "empty"


def test_a_pick_nonce_from_an_earlier_run_is_gone():
    server = SimpleNamespace(pick_targets={"abc": {"handle": "p:1", "path": [0, 1], "tag": "h1"}})
    assert text_edit._target(server, {"nonce": "abc"}) == ("p:1", [0, 1], "h1")
    with pytest.raises(text_edit.Refusal) as exc:
        text_edit._target(server, {"nonce": "zzz"})
    assert exc.value.status == 404


# ── the live locate: the pick machinery, its own CDP session, the page's runs ──

async def test_live_locate_reresolves_through_the_picker(monkeypatch, tmp_path):
    calls = []

    class FakeCDP:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def call(self, method, **params):
            calls.append(method)
            if method == "Runtime.evaluate":
                return {"result": {"objectId": "obj"}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": {"nodes": [T(HEADING), E("code", "page.tsx"), T(" file.")],
                                             "copies": 1, "truncated": False}}}
            return {}

    source = {"path": "app/page.tsx"}

    class FakePicker:
        def __init__(self, cdp, manager):
            self.maps, self._origin = {}, "http://localhost:3000"

        async def prepare(self):
            return server

        async def _inspect(self, x, y, *, path=None, move=None, handle=None):
            if handle:  # a reload replaced the page: the handle is gone, the DOM path still holds
                raise ValueError
            return {"tag": "h1", "handle": "p2:1", "path": path}, (0, 0), (800, 600)

        async def _resolve(self, resolver, element):
            return SimpleNamespace(path=source["path"], line=17)

        async def _location(self, root, found):
            return found.path, found.line, "exact"

        async def disable(self):
            calls.append("disable")

    server = SimpleNamespace(project="app", root=str(tmp_path), running=lambda: True,
                             url_seen=SimpleNamespace(is_set=lambda: True),
                             command=SimpleNamespace(framework="next"),
                             pick_targets={"n1": {"handle": "p1:4", "path": [1, 0, 2], "tag": "h1"}})
    monkeypatch.setattr(text_edit.browser_stream, "resolve_page_target", lambda *a, **k: ("ws://page", ""))
    monkeypatch.setattr(text_edit.browser_stream, "CDPStream", lambda *a, **k: FakeCDP())
    monkeypatch.setattr(text_edit.pick, "Picker", FakePicker)
    manager = SimpleNamespace(server=server)
    found = await text_edit.live_locate({}, manager, {"nonce": "n1"})
    assert (found.path, found.line, found.status, found.tag, found.project) == ("app/page.tsx", 17, "exact", "h1", "app")
    assert [n["t"] for n in found.nodes] == ["text", "el", "text"] and found.root == tmp_path.resolve()
    assert calls[-1] == "disable"
    source["path"] = "node_modules/next/dist/client/image.js"
    assert (await text_edit.live_locate({}, manager, {"nonce": "n1"})).status == "outside"


# ── r7: the routes actually serve when the host mounts the plugin ──

def _mounted_client(monkeypatch) -> TestClient:
    """register() through the real PluginRegistry, mounted by the real _mount_plugin_routers."""
    from graph.plugins.registry import PluginRegistry
    from runtime.state import STATE
    from server.plugin_wiring import _mount_plugin_routers

    monkeypatch.setattr(pkg.preflight.shutil, "which", lambda name: None)  # no CLI probe
    registry = PluginRegistry("agent_browser", REPO / "plugins" / "agent_browser", config={})
    pkg.register(registry)
    prefixes = [r["prefix"] for r in registry.routers]
    assert prefixes.count("/api/plugins/agent_browser") == 1
    app = FastAPI()
    monkeypatch.setattr(STATE, "fastapi_app", app, raising=False)
    monkeypatch.setattr(STATE, "plugin_router_keys", set(), raising=False)
    monkeypatch.setattr(STATE, "plugin_router_routes", {}, raising=False)
    auth.install(app, bearer_token="console", federation_token="peer", fleet_token="fleet",
                 api_key="", allowed_origins_raw="")
    _mount_plugin_routers([{"plugin_id": "agent_browser", **r} for r in registry.routers])
    return TestClient(app, headers={"Authorization": "Bearer console"})


def test_the_routes_serve_through_the_hosts_real_mount(monkeypatch):
    """The host keeps ONE router per plugin and prefix and drops a second, so the text edit
    routes must ride inside the panel data router; if they didn't, every call here 404s."""
    client = _mounted_client(monkeypatch)
    for route, body in (("/resolve", {}), ("/save", {"run": 0}), ("/undo", None)):
        response = client.post(API + route, json=body)
        assert response.status_code != 404, (route, response.text)
        assert response.status_code in (400, 409), (route, response.status_code, response.text)
    # …and they keep the operator gate the panel data routes carry.
    assert client.post(API + "/undo", headers={"Authorization": "Bearer fleet"}).status_code in (401, 403)


def test_a_dirty_draft_refuses_undo_through_the_hosts_real_mount(monkeypatch, tmp_path):
    root = (tmp_path / "app").resolve()
    shutil.copytree(FIXTURES / "next-app", root)
    cfg = SimpleNamespace(filesystem_enabled=True,
                          filesystem_projects=[{"name": "app", "path": str(root), "write": True}])
    monkeypatch.setattr(HOST, "config", lambda: cfg)
    monkeypatch.setattr(text_edit, "_publish", lambda project, paths: None)
    page = Page(root)
    monkeypatch.setattr(text_edit, "live_locate", lambda cfg, manager, ref: page.locate(ref))
    client = _mounted_client(monkeypatch)
    r = SimpleNamespace(client=client, page=page)
    path = root / "app/page.tsx"
    before = path.read_bytes()
    next_heading(r)
    assert save(r, "h1", 0, "Edit ").status_code == 200
    saved = path.read_bytes()
    response = client.post(API + "/undo", json={"dirty_files": ["app/page.tsx"]})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "dirty" and response.json()["detail"]["file"] == "app/page.tsx"
    assert path.read_bytes() == saved
    assert client.post(API + "/undo").status_code == 200
    assert path.read_bytes() == before
