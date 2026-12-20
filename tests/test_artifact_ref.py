"""The artifact-ref chip (#3617): the plugin component-kind seam, the artifact tools'
component tail, its validator, and the /refs metadata route the console chip reads.

The shell's `protoArtifact:select` BEHAVIOUR is exercised in a real browser (the e2e
suite + the Chromium harness); here we pin the contract strings it must keep."""

from __future__ import annotations

from pathlib import Path

import pytest

from graph import components
from graph.components import extract_component, strip_component
from graph.plugins import loader as plugin_loader
from graph.plugins.loader import load_plugins
from graph.plugins.registry import PluginRegistry
from tests.test_artifact_plugin import _app, _load


@pytest.fixture(autouse=True)
def _clean_plugin_components():
    """Every test starts (and ends) with no plugin kinds live — the set is module state."""
    components.set_plugin_components(None)
    yield
    components.set_plugin_components(None)


def _live(art):
    """Make the artifact plugin's kind live, the way server/agent_init does after a load."""
    components.set_plugin_components({art._ref.ARTIFACT_REF: art._ref.validate_artifact_ref})


# ── the seam ──────────────────────────────────────────────────────────────────────────


def test_unregistered_plugin_kind_is_not_extracted():
    s = "x\n" + components.encode_component("artifact-ref", {"artifact_id": "a", "version": 1, "kind": "html"})
    assert extract_component(s) is None  # not a core kind, and no plugin registered it


def test_registered_plugin_kind_extracts_only_when_its_validator_passes():
    components.set_plugin_components({"thing-ref": lambda p: None if p.get("id") == "ok" else "bad id"})
    good = extract_component("t " + components.encode_component("thing-ref", {"id": "ok"}))
    assert good == {"component": "thing-ref", "props": {"id": "ok"}}
    assert extract_component("t " + components.encode_component("thing-ref", {"id": "nope"})) is None


def test_a_raising_validator_drops_the_payload_not_the_turn():
    def boom(props):
        raise RuntimeError("plugin bug")

    components.set_plugin_components({"thing-ref": boom})
    assert extract_component("t " + components.encode_component("thing-ref", {})) is None


def test_plugin_kinds_cannot_shadow_or_loosen_core_kinds():
    # A plugin registering `code-ref` with a permissive validator must NOT replace its strict schema.
    components.set_plugin_components({"code-ref": lambda p: None, "table": lambda p: "never"})
    assert components.plugin_component_types() == ()
    assert extract_component("x " + components.encode_component("code-ref", {"project": "r"})) is None
    assert extract_component("x " + components.encode_component("table", {"rows": []})) is not None


def test_set_plugin_components_skips_bad_names_and_non_callables():
    components.set_plugin_components({"Bad Name": lambda p: None, "ok-kind": "not callable", "fine": lambda p: None})
    assert components.plugin_component_types() == ("fine",)
    components.set_plugin_components({})  # a reload with the plugin disabled clears it
    assert components.plugin_component_types() == ()


def test_registry_register_component_refuses_core_invalid_and_duplicate(caplog):
    reg = PluginRegistry("p", Path("/tmp"))

    def v(props):
        return None

    def v2(props):
        return None

    reg.register_component("thing-ref", v)
    reg.register_component("code-ref", v)  # core kind — refused
    reg.register_component("Thing", v)  # not lowercase kebab — refused
    reg.register_component("other", None)  # not callable — refused
    reg.register_component("thing-ref", v2)  # duplicate — first wins
    assert reg.components == {"thing-ref": v}


def test_show_component_never_builds_a_plugin_kind():
    from tools.lg_tools import show_component

    components.set_plugin_components({"artifact-ref": lambda p: None})
    out = show_component.invoke({"component": "artifact-ref", "props": {}})
    assert out.startswith("Error: unknown component")
    assert extract_component(out) is None


_KIND_PLUGIN = """
def register(registry):
    registry.register_component("thing-ref", lambda props: None)
"""


def _make_plugin(root: Path, pid: str, body: str) -> None:
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "protoagent.plugin.yaml").write_text(
        f"id: {pid}\nname: {pid}\nversion: 0.1.0\nenabled: true\n", encoding="utf-8"
    )
    (d / "__init__.py").write_text(body, encoding="utf-8")


def test_loader_collects_plugin_components_first_wins(tmp_path, monkeypatch):
    from graph.config import LangGraphConfig

    root = tmp_path / "plugins"
    _make_plugin(root, "ap", _KIND_PLUGIN)
    _make_plugin(root, "bp", _KIND_PLUGIN)
    monkeypatch.setattr(plugin_loader, "_plugin_roots", lambda config: [root])
    res = load_plugins(LangGraphConfig())
    assert set(res.components) == {"thing-ref"}
    metas = {m["id"]: m for m in res.meta}
    assert metas["ap"]["components"] == ["thing-ref"]


def test_agent_init_applies_and_clears_plugin_components():
    from types import SimpleNamespace

    from server.agent_init import _apply_plugin_registries

    empty = dict(goal_verifiers={}, goal_hooks=[], watch_hooks=[], lifecycle_hooks=[])
    _apply_plugin_registries(SimpleNamespace(**empty, components={"thing-ref": lambda p: None}))
    assert components.plugin_component_types() == ("thing-ref",)
    _apply_plugin_registries(SimpleNamespace(**empty))  # a bundle without the field → cleared
    assert components.plugin_component_types() == ()


# ── the artifact plugin's chip ──────────────────────────────────────────────────────────


def test_register_contributes_the_artifact_ref_kind(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    reg = PluginRegistry("artifact", Path(art.__file__).parent)
    art.register(reg)
    assert set(reg.components) == {"artifact-ref"}
    assert art._ref.EMIT is True


def test_register_on_a_host_without_the_seam_turns_the_tail_off(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)

    class OldRegistry:
        def __getattr__(self, name):
            if name == "register_component":
                raise AttributeError(name)
            return lambda *a, **k: None

    art.register(OldRegistry())
    assert art._ref.EMIT is False
    out = art.show_artifact.invoke({"kind": "html", "code": "<p/>"})
    assert "\x1e" not in out  # no raw sentinel in a card the host can't lift it out of


def test_every_create_and_revise_tool_emits_a_valid_ref(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    _live(art)
    # placement="panel" keeps this exercising the panel ref shape (no inline flag) now that the
    # default is inline — the point here is that every create/revise tool emits a valid chip.
    out = art.show_artifact.invoke(
        {"kind": "html", "code": "<h1>Hi</h1>", "title": "  My\n  page ", "placement": "panel"}
    )
    comp = extract_component(out)
    aid = art._read_store()["artifacts"][0]["id"]
    assert comp == {
        "component": "artifact-ref",
        "props": {"artifact_id": aid, "version": 1, "versions_total": 1, "title": "My page", "kind": "html"},
    }
    # The model/card text is unchanged — the tail sits after it and strips cleanly.
    assert strip_component(out).startswith(f"Created html artifact {aid}")

    out = art.update_artifact.invoke({"old_string": "Hi", "new_string": "Yo"})
    assert strip_component(out) == f"Updated artifact {aid} → version 2."
    assert extract_component(out)["props"]["version"] == 2

    out = art.rewrite_artifact.invoke({"code": "<h1>New</h1>", "title": "Renamed"})
    props = extract_component(out)["props"]
    assert props["version"] == 3 and props["title"] == "Renamed"

    f = tmp_path / "notes.txt"
    f.write_text("hello", encoding="utf-8")
    out = art.save_file_artifact.invoke({"path": str(f)})
    props = extract_component(out)["props"]
    assert props["kind"] == "file" and props["version"] == 1 and props["title"] == "notes.txt"
    assert strip_component(out).startswith("Saved file artifact ")


def test_refusals_carry_no_chip(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    _live(art)
    assert extract_component(art.update_artifact.invoke({"old_string": "x", "new_string": "y"})) is None
    assert extract_component(art.show_artifact.invoke({"kind": "gif", "code": "x"})) is None
    art.show_artifact.invoke({"kind": "html", "code": "<p/>"})
    assert extract_component(art.update_artifact.invoke({"old_string": "nope", "new_string": "y"})) is None


def test_ref_version_is_the_lifetime_number_past_the_cap(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_MAX_VERSIONS", "2")
    art = _load(monkeypatch, tmp_path)
    _live(art)
    art.show_artifact.invoke({"kind": "html", "code": "v1"})
    for i in range(2, 5):
        out = art.rewrite_artifact.invoke({"code": f"v{i}"})
    # The model text reports the POSITION (2 — only two kept); the chip names the version for good.
    assert "→ version 2." in strip_component(out)
    assert extract_component(out)["props"]["version"] == 4


def test_long_titles_are_clipped_to_the_validator_bound(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    _live(art)
    out = art.show_artifact.invoke({"kind": "svg", "code": "<svg/>", "title": "t" * 500})
    title = extract_component(out)["props"]["title"]
    assert len(title) == art._ref.TITLE_MAX and title.endswith("…")


@pytest.mark.parametrize(
    "bad",
    [
        {"artifact_id": "", "version": 1, "kind": "html"},
        {"artifact_id": "a" * 65, "version": 1, "kind": "html"},
        {"artifact_id": 7, "version": 1, "kind": "html"},
        {"artifact_id": "a", "version": 0, "kind": "html"},
        {"artifact_id": "a", "version": True, "kind": "html"},
        {"artifact_id": "a", "version": "2", "kind": "html"},
        {"artifact_id": "a", "version": 3, "versions_total": 2, "kind": "html"},
        {"artifact_id": "a", "version": 1, "kind": "exe"},
        {"artifact_id": "a", "version": 1, "kind": "html", "title": "x" * 201},
        {"artifact_id": "a", "version": 1, "kind": "html", "title": 5},
        {"artifact_id": "a", "version": 1, "kind": "html", "code": "<script>"},  # never content
    ],
)
def test_validator_rejects_bad_props(monkeypatch, tmp_path, bad):
    art = _load(monkeypatch, tmp_path)
    _live(art)
    assert art._ref.validate_artifact_ref(bad) is not None
    assert extract_component("x " + components.encode_component("artifact-ref", bad)) is None


def test_validator_accepts_minimal_props(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    assert art._ref.validate_artifact_ref({"artifact_id": "a", "version": 2, "kind": "file"}) is None


# ── inline placement (ADR 0118 D2/D3) ────────────────────────────────────────────────────


def test_explicit_panel_show_emits_no_inline_or_height(monkeypatch, tmp_path):
    # r3: an explicit placement="panel" opens the panel even for a frame-renderable kind — its
    # result text and ref payload are byte-for-byte the pre-inline panel shape (no inline/height),
    # and no placement key is persisted (the pre-0118 store shape).
    art = _load(monkeypatch, tmp_path)
    _live(art)
    code = "<h1>Hi</h1>"
    out = art.show_artifact.invoke({"kind": "html", "code": code, "title": "Doc", "placement": "panel"})
    aid = art._read_store()["artifacts"][0]["id"]
    assert extract_component(out)["props"] == {
        "artifact_id": aid,
        "version": 1,
        "versions_total": 1,
        "title": "Doc",
        "kind": "html",
    }
    assert "placement" not in art._read_store()["artifacts"][0]
    assert strip_component(out) == (
        f"Created html artifact {aid} ({len(code)} chars) — now showing in the Artifact panel. "
        "Edit it with update_artifact(old_string, new_string) or rewrite_artifact(code)."
    )


def test_inline_show_result_says_inline_in_the_chat(monkeypatch, tmp_path):
    # #4124: an inline artifact's reply says where it ACTUALLY shows — inline in the chat — never
    # "now showing in the Artifact panel", which sends the model telling the user to open the panel.
    art = _load(monkeypatch, tmp_path)
    _live(art)
    code = "<h1>Hi</h1>"
    out = art.show_artifact.invoke({"kind": "html", "code": code, "title": "Doc"})
    aid = art._read_store()["artifacts"][0]["id"]
    assert strip_component(out) == (
        f"Created html artifact {aid} ({len(code)} chars) — now showing inline in the chat. "
        "Edit it with update_artifact(old_string, new_string) or rewrite_artifact(code)."
        # #4076: no verdict can ride an inline create — the reply names the check to make.
        f" The render result arrives once the chat frame mounts — call check_artifact('{aid}') "
        "before telling the user it works."
    )
    assert "panel" not in strip_component(out).lower()


def test_check_artifact_is_inline_aware_without_a_verdict(monkeypatch, tmp_path):
    # #4124: with no render verdict yet, an INLINE artifact's check says it's inline in the chat —
    # it never tells anyone to open the panel. #4144/#4147: and never invites a re-check loop.
    # A PANEL artifact keeps the open-the-panel hint, since that's where it renders.
    art = _load(monkeypatch, tmp_path)
    art.show_artifact.invoke({"kind": "html", "code": "<p>a</p>"})
    inline_id = art._read_store()["artifacts"][0]["id"]
    out = art.check_artifact.invoke({"artifact_id": inline_id})
    assert "no render result yet" in out
    assert "inline in the chat" in out and "can't be confirmed" in out
    assert "check again" not in out.lower() and "Don't keep re-checking" in out
    assert "panel" not in out.lower()

    art.show_artifact.invoke({"kind": "html", "code": "<p>b</p>", "placement": "panel"})
    panel_id = art._read_store()["artifacts"][0]["id"]
    out = art.check_artifact.invoke({"artifact_id": panel_id})
    assert "no render result yet" in out and "Artifact panel may be closed" in out
    assert "inline" not in out


@pytest.mark.parametrize(
    "kind,code",
    [
        ("html", "<p>hi</p>"),
        ("svg", "<svg/>"),
        ("mermaid", "graph TD;A-->B;"),
        ("react", "function App(){return null}"),
        ("vega-lite", '{"mark":"point","data":{"values":[{"x":1}]}}'),
    ],
)
def test_default_placement_is_inline_for_interactive_kinds(monkeypatch, tmp_path, kind, code):
    # r1: with NO placement argument, a frame-renderable kind now defaults to INLINE (ADR 0118 D2;
    # 2026-10-10 operator decision) — the chip carries inline: true, no fallback note, and the
    # store records placement="inline" so later edits stay inline.
    art = _load(monkeypatch, tmp_path)
    _live(art)
    out = art.show_artifact.invoke({"kind": kind, "code": code})
    props = extract_component(out)["props"]
    assert props["inline"] is True
    assert props["kind"] == kind
    assert "can't render inline" not in strip_component(out)
    assert art._read_store()["artifacts"][0]["placement"] == "inline"


def test_default_placement_on_markdown_is_silent_panel(monkeypatch, tmp_path):
    # r2: a non-frame kind under the DEFAULT goes to the panel SILENTLY — no fallback note, no
    # inline flag on the chip, and no placement key persisted (the pre-0118 panel shape).
    art = _load(monkeypatch, tmp_path)
    _live(art)
    out = art.show_artifact.invoke({"kind": "markdown", "code": "# Hi"})
    assert "can't render inline" not in strip_component(out)
    assert "inline" not in extract_component(out)["props"]
    assert "placement" not in art._read_store()["artifacts"][0]


def test_service_default_placement_matches_the_tool(monkeypatch, tmp_path):
    # r5: artifact.show's default placement matches show_artifact — a frame kind defaults to inline,
    # and a non-frame kind defaults silently to the panel (no note, no inline flag).
    art = _load(monkeypatch, tmp_path)
    _live(art)
    r = art.show_service(kind="svg", code="<svg/>", title="S")
    assert r["ok"] is True
    assert extract_component(r["ref"])["props"]["inline"] is True
    r2 = art.show_service(kind="markdown", code="# Hi")
    assert "can't render inline" not in r2["message"]
    assert "inline" not in extract_component(r2["ref"])["props"]


@pytest.mark.parametrize(
    "kind,code",
    [
        ("html", "<p>hi</p>"),
        ("svg", "<svg/>"),
        ("mermaid", "graph TD;A-->B;"),
        ("react", "function App(){return null}"),
        ("vega-lite", '{"mark":"point","data":{"values":[{"x":1}]}}'),
    ],
)
def test_inline_placement_emits_inline_ref(monkeypatch, tmp_path, kind, code):
    # r2: inline on a frame-renderable kind carries inline: true (and no spurious fallback note).
    art = _load(monkeypatch, tmp_path)
    _live(art)
    out = art.show_artifact.invoke({"kind": kind, "code": code, "placement": "inline"})
    props = extract_component(out)["props"]
    assert props["inline"] is True
    assert props["kind"] == kind
    assert "can't render inline" not in strip_component(out)


def test_inline_on_unsupported_kind_falls_back_to_panel(monkeypatch, tmp_path):
    # r3: markdown can't render inline → panel, with a note in the result and no inline flag.
    art = _load(monkeypatch, tmp_path)
    _live(art)
    out = art.show_artifact.invoke({"kind": "markdown", "code": "# Hi", "placement": "inline"})
    assert "markdown can't render inline" in strip_component(out)
    assert "inline" not in extract_component(out)["props"]


def test_inline_placement_flows_through_the_show_service(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    _live(art)
    r = art.show_service(kind="svg", code="<svg/>", title="S", placement="inline")
    assert r["ok"] is True
    assert extract_component(r["ref"])["props"]["inline"] is True
    r2 = art.show_service(kind="markdown", code="# Hi", placement="inline")
    assert "markdown can't render inline" in r2["message"]
    assert "inline" not in extract_component(r2["ref"])["props"]


def test_inline_placement_survives_update_and_rewrite(monkeypatch, tmp_path):
    # The create-review regression: placement is a property of the ARTIFACT (persisted in the
    # store), so update_artifact / rewrite_artifact keep every later version's chip inline rather
    # than silently panelling it — neither tool takes (or needs) a placement argument.
    art = _load(monkeypatch, tmp_path)
    _live(art)
    art.show_artifact.invoke({"kind": "html", "code": "<p>v1</p>", "placement": "inline"})
    aid = art._read_store()["artifacts"][0]["id"]
    assert art._read_store()["artifacts"][0]["placement"] == "inline"

    up = art.update_artifact.invoke({"old_string": "v1", "new_string": "v2"})
    assert extract_component(up)["props"]["inline"] is True
    rw = art.rewrite_artifact.invoke({"code": "<p>v3</p>"})
    rw_props = extract_component(rw)["props"]
    assert rw_props["inline"] is True and rw_props["artifact_id"] == aid


def test_panel_artifact_stays_panel_across_update_and_rewrite(monkeypatch, tmp_path):
    # The mirror case: an explicit-panel artifact never gains an inline flag on edit, and the
    # store carries no placement key at all — the pre-0118 shape, byte-for-byte.
    art = _load(monkeypatch, tmp_path)
    _live(art)
    art.show_artifact.invoke({"kind": "html", "code": "<p>v1</p>", "placement": "panel"})
    assert "placement" not in art._read_store()["artifacts"][0]
    up = art.update_artifact.invoke({"old_string": "v1", "new_string": "v2"})
    assert "inline" not in extract_component(up)["props"]
    rw = art.rewrite_artifact.invoke({"code": "<p>v3</p>"})
    assert "inline" not in extract_component(rw)["props"]


def test_validator_sanitizes_inline_and_height(monkeypatch, tmp_path):
    # r4: a non-bool inline and a non-int height are DROPPED (payload still valid); an int height
    # is clamped into [HEIGHT_MIN, HEIGHT_MAX]. A real bool / in-range int is kept untouched.
    art = _load(monkeypatch, tmp_path)
    v = art._ref.validate_artifact_ref

    bad = {"artifact_id": "a", "version": 1, "kind": "html", "inline": "yes", "height": "tall"}
    assert v(bad) is None
    assert "inline" not in bad and "height" not in bad

    high = {"artifact_id": "a", "version": 1, "kind": "html", "height": 5000}
    assert v(high) is None and high["height"] == art._ref.HEIGHT_MAX

    low = {"artifact_id": "a", "version": 1, "kind": "html", "height": 10}
    assert v(low) is None and low["height"] == art._ref.HEIGHT_MIN

    floaty = {"artifact_id": "a", "version": 1, "kind": "html", "height": 300.5}
    assert v(floaty) is None and "height" not in floaty  # a float is not an int → dropped

    boolheight = {"artifact_id": "a", "version": 1, "kind": "html", "height": True}
    assert v(boolheight) is None and "height" not in boolheight  # bool is not a height

    good = {"artifact_id": "a", "version": 1, "kind": "html", "inline": True, "height": 400}
    assert v(good) is None and good == {
        "artifact_id": "a",
        "version": 1,
        "kind": "html",
        "inline": True,
        "height": 400,
    }


def test_write_tools_declare_stream_args(monkeypatch, tmp_path):
    # r5: the three write tools carry stream_args: "code" metadata; save_file_artifact does not.
    art = _load(monkeypatch, tmp_path)
    for t in (art.show_artifact, art.update_artifact, art.rewrite_artifact):
        assert t.metadata == {"stream_args": "code"}
    assert "stream_args" not in (art.save_file_artifact.metadata or {})


# ── /refs ───────────────────────────────────────────────────────────────────────────────


def test_refs_route_reports_counts_and_omits_missing(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ARTIFACT_MAX_VERSIONS", "2")
    art = _load(monkeypatch, tmp_path)
    art.show_artifact.invoke({"kind": "html", "code": "v1", "title": "Doc"})
    for i in range(2, 5):
        art.rewrite_artifact.invoke({"code": f"v{i}"})
    aid = art._read_store()["artifacts"][0]["id"]
    polled = []
    monkeypatch.setattr(art._render_status, "_note_poll", lambda: polled.append(1))
    c = TestClient(_app(art))
    r = c.get("/api/plugins/artifact/refs", params={"ids": f"{aid},gone,{aid}"})
    assert r.status_code == 200
    assert r.json() == {"artifacts": {aid: {"title": "Doc", "kind": "html", "version_count": 4, "oldest": 3}}}
    assert polled == []  # a transcript chip is not a live renderer (#1458's wait stays honest)
    assert c.get("/api/plugins/artifact/refs").json() == {"artifacts": {}}


# ── the shell's deep-link contract ──────────────────────────────────────────────────────


def test_shell_select_is_embedder_only_and_versioned_by_lifetime_number(monkeypatch, tmp_path):
    js = _load(monkeypatch, tmp_path)._SHELL_JS
    assert 'm.type!=="protoArtifact:select" || !fromEmbedder(e)' in js
    # Only the embedding window — never the nested artifact frame (model code) or self.
    assert "window.parent===window || e.source!==window.parent" in js
    assert "e.origin===anc[0]" in js
    # Lifetime numbering, older version pins (auto-follow off), newest follows.
    assert "idx=want-(vtot-a.versions.length)-1" in js
    assert "selVer=Math.max(0,idx); followNewest=false;" in js
    # A request that can't resolve after a FRESH poll — one issued after it arrived — (deleted/
    # evicted) is dropped; a poll already in flight when it arrived can't drop it.
    assert "if(!a){ if(seq>pendingSel.after) pendingSel=null; return false; }" in js
    assert "pendingSel={id:id, ver:ver, after:pollSeq, page:page};" in js
    assert '" of "+vtot' in js


def test_shell_pdf_deep_link_page_reaches_the_viewer(monkeypatch, tmp_path):
    # #4748: the chip's optional page rides the select, is armed as a one-shot per artifact, folded
    # into the PDF frame's cfg for the rendered version, and scrolled to once the pages are laid out.
    js = _load(monkeypatch, tmp_path)._SHELL_JS
    # The listener reads an untrusted m.page (finite, floored, ≥ 1, else 0) and stores it on pendingSel.
    assert 'var page=(typeof m.page==="number" && isFinite(m.page) && Math.floor(m.page)>=1) ? Math.floor(m.page) : 0;' in js
    # takePendingSel arms a one-shot page bound to the artifact (a plain select clears any stale one).
    assert "pendingPage = (page>0) ? {id:a.id, page:page} : null;" in js
    # render consumes the request; pdfDoc receives only the page for this render.
    assert "pendingPage=null;  // Consume every select" in js
    assert "if(page>0) cfg.page=page;" in js
    # artPdf jumps to the page once the slots are laid out; go() clamps a too-large page to the last.
    # the page is absolute: a windowed PDF (#5999) offsets it into its window of pages
    assert "var rel=(+cfg.page||1)-off;" in js and "if(rel>1) go(Math.min(rel, count));" in js


@pytest.mark.parametrize("page", [1, 46])
def test_ref_page_is_kept_and_carried_in_tail(monkeypatch, tmp_path, page):
    art = _load(monkeypatch, tmp_path)
    _live(art)
    saved = {"id": "a", "kind": "file", "title": "Rules", "version_count": 1, "versions": [{}]}
    props = art._ref.ref_props(saved, page=page)
    assert art._ref.validate_artifact_ref(props) is None
    assert props["page"] == page
    assert extract_component(art._ref.ref_tail(saved, page=page))["props"] == props
    default = {"artifact_id": "a", "version": 1, "versions_total": 1, "title": "Rules", "kind": "file"}
    assert art._ref.ref_props(saved) == default
    assert art._ref.ref_props(saved, page=0) == default


@pytest.mark.parametrize("page", [None, 0, -1, True, False, "46", 1.5, [], {}])
def test_validator_drops_malformed_page_without_rejecting_ref(monkeypatch, tmp_path, page):
    art = _load(monkeypatch, tmp_path)
    props = {"artifact_id": "a", "version": 1, "kind": "file", "page": page}
    assert art._ref.validate_artifact_ref(props) is None
    assert "page" not in props


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("link", [False, True])
@pytest.mark.parametrize("filename,page,reason", [("notes.txt", 46, "only supported for a PDF"), ("rules.pdf", -1, "1-based")])
def test_save_file_refuses_invalid_page_before_saving(monkeypatch, tmp_path, link, filename, page, reason):
    from tests.test_artifact_linked import _fence

    store_dir = tmp_path / "store"
    art = _load(monkeypatch, store_dir)
    _live(art)
    path = tmp_path / filename
    path.write_bytes(b"test")
    _fence(monkeypatch, art, workspace=tmp_path)
    out = art.save_file_artifact.invoke({"path": str(path), "link": link, "page": page})
    assert reason in out
    assert extract_component(out) is None
    assert art._read_store()["artifacts"] == []
    assert not art._store._blob_root().exists()


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("link", [False, True])
@pytest.mark.parametrize("page", [None, 0, 46])
def test_save_pdf_page_ref_and_default_reply(monkeypatch, tmp_path, link, page):
    from pypdf import PdfWriter

    from tests.test_artifact_linked import _fence

    art = _load(monkeypatch, tmp_path / "store")
    _live(art)
    path = tmp_path / "rules.pdf"
    writer = PdfWriter()
    for _ in range(46):
        writer.add_blank_page(width=72, height=72)
    writer.write(path)
    _fence(monkeypatch, art, workspace=tmp_path)
    args = {"path": str(path), "link": link}
    if page is not None:
        args["page"] = page
    out = art.save_file_artifact.invoke(args)
    props = extract_component(out)["props"]
    saved = art._read_store()["artifacts"][0]
    assert props == art._ref.ref_props(saved, page=page)
    if page:
        assert props["page"] == 46
        assert " — opens at page 46" in strip_component(out)
    else:
        assert "page" not in props
        assert "opens at page" not in strip_component(out)
    assert bool(saved.get("linked")) == link


@pytest.mark.platform_sensitive
def test_pdf_page_reselect_consumes_each_request_without_leaking(monkeypatch, tmp_path):
    """Run real selection/render logic: same-key citations navigate, polls do not."""
    from tests.test_artifact_slides import _js_function, _node

    js = _load(monkeypatch, tmp_path)._SHELL_JS
    functions = "\n".join(_js_function(js, name) for name in ("total", "takePendingSel", "render"))
    out = _node(
        functions
        + r"""
var arts=[{id:'pdf', kind:'file', versions:[{ts:1, pdf:true}, {ts:2, pdf:true}]}];
var selId='pdf', selVer=null, followNewest=true, lastRendered='', pendingSel=null, pendingPage=null;
var editing=false, renderingId, renderingVer, renderingTs, renderingN, renderingLinks, linkLabels;
var $bar={style:{}}, $empty={style:{}}, $frame={style:{}}, $edit={style:{}}, $vnav={style:{}}, $open={style:{}};
var $vlabel={}, $vprev={}, $vnext={}, frames=[];
var frameNav={set:function(doc){frames.push(doc);}, clear:function(){}};
function selArt(){return arts[0];}
function verIdx(a){return selVer===null ? a.versions.length-1 : selVer;}
function atNewest(){return true;}
function saveSel(){} function pptxReset(){} function mediaReset(){} function renderLinks(){} function openMint(){}
function slidesOk(){return false;} function docxOk(){return false;} function isVideoFile(){return false;}
function pdfOk(v){return !!v.pdf;} function pdfWin(){return false;}
function fileCard(v, note, page){return {ts:v.ts, page:page};}
function select(ver,page){pendingSel={id:'pdf',ver:ver,page:page}; takePendingSel(0); render();}
render();
select(2,46); select(2,12); render(); render();
select(2,1); select(2,0); select(2,undefined);
// Moving away and back must not revive the last citation.
selVer=0; render(); selVer=null; render();
// A citation to a version without a preview is consumed immediately.
arts[0].versions[0].pdf=false;
select(1,46); selVer=null; render();
// A fresh agent version also starts without an inherited citation.
arts[0].versions.push({ts:3,pdf:true}); render();
console.log(JSON.stringify({frames:frames,pending:pendingPage}));
"""
    )
    assert out == {
        "frames": [
            {"ts": 2, "page": 0},
            {"ts": 2, "page": 46},
            {"ts": 2, "page": 12},
            {"ts": 2, "page": 1},
            {"ts": 1, "page": 0},
            {"ts": 2, "page": 0},
            {"ts": 1, "page": 0},
            {"ts": 2, "page": 0},
            {"ts": 3, "page": 0},
        ],
        "pending": None,
    }
