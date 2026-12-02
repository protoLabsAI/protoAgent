"""set_theme — the agent changes its own console theme (preset, custom, or both)."""

from __future__ import annotations

import json

import pytest

from tools import theme_tools
from tools.theme_tools import THEME_FAMILIES, set_theme


@pytest.fixture
def theme_file(tmp_path, monkeypatch):
    f = tmp_path / "config" / "theme.json"
    monkeypatch.setattr(theme_tools, "_theme_path", lambda: f)
    published: list[tuple[str, dict]] = []
    from graph.plugins.host import HOST

    monkeypatch.setattr(HOST, "publish", lambda topic, data, **_: published.append((topic, data)))
    return f, published


def _run(**kw) -> str:
    return set_theme.invoke(kw)


def _saved(f) -> dict:
    return json.loads(f.read_text())


def test_preset_writes_family_id_and_mode_and_tells_the_console(theme_file):
    f, published = theme_file
    out = _run(preset="dracula", mode="dark")
    assert "dracula" in out
    assert _saved(f) == {"mode": "dark", "overrides": {}, "preset": "dracula", "edits": []}
    assert published == [("theme.changed", {"theme": _saved(f)})]


def test_preset_with_custom_colors_records_them_as_edits(theme_file):
    f, _ = theme_file
    _run(preset="gruvbox", overrides={"--pl-color-accent": "#8b0000"})
    blob = _saved(f)
    assert blob["preset"] == "gruvbox"
    assert blob["overrides"] == {"--pl-color-accent": "#8b0000"}
    assert blob["edits"] == ["--pl-color-accent"]


def test_custom_only_merges_over_current_custom_colors(theme_file):
    f, _ = theme_file
    _run(overrides={"--pl-color-bg": "#111111"}, mode="dark")
    _run(overrides=json.dumps({"color-accent": "#c0392b"}))  # JSON string + forgiving key
    blob = _saved(f)
    assert "preset" not in blob
    assert blob["overrides"] == {"--pl-color-bg": "#111111", "--pl-color-accent": "#c0392b"}
    assert blob["mode"] == "dark"


def test_mode_switch_on_a_preset_keeps_only_the_edits(theme_file):
    f, _ = theme_file
    # A panel-saved blob carries the whole family palette for the old mode in overrides.
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({
        "mode": "dark",
        "preset": "nord",
        "overrides": {"--pl-color-bg": "#2e3440", "--pl-color-accent": "#ff0000"},
        "edits": ["--pl-color-accent"],
    }))
    _run(mode="light")
    assert _saved(f) == {
        "mode": "light",
        "overrides": {"--pl-color-accent": "#ff0000"},
        "preset": "nord",
        "edits": ["--pl-color-accent"],
    }


def test_new_preset_drops_earlier_custom_colors(theme_file):
    f, _ = theme_file
    _run(overrides={"--pl-color-accent": "#c0392b"})
    _run(preset="nord")
    assert _saved(f)["overrides"] == {}


def test_reset_deletes_the_theme(theme_file):
    f, published = theme_file
    _run(preset="nord")
    out = _run(reset=True)
    assert not f.exists()
    assert "default" in out
    assert published[-1] == ("theme.changed", {"theme": None})


def test_no_arguments_reports_current_theme_and_presets(theme_file):
    f, published = theme_file
    _run(preset="phosphor", mode="light")
    published.clear()
    report = json.loads(_run())
    assert "phosphor" in report["current"]
    assert "dracula" in report["presets"]
    assert published == []


@pytest.mark.parametrize(
    "kw, needle",
    [
        ({"preset": "hotdog"}, "no preset named"),
        ({"mode": "sepia"}, "mode must be"),
        ({"overrides": {"color": "red"}}, "not a theme token"),
        ({"overrides": {"--pl-color-bg": "red; background:url(x)"}}, "not a plain CSS value"),
        ({"overrides": {"--pl-color-bg": "</style><script>"}}, "not a plain CSS value"),
        ({"overrides": {"--pl-color-bg": 3}}, "needs a CSS value"),
        ({"overrides": "{not json"}, "not valid JSON"),
    ],
)
def test_bad_input_is_refused_and_writes_nothing(theme_file, kw, needle):
    f, published = theme_file
    out = _run(**kw)
    assert out.startswith("Error:") and needle in out
    assert not f.exists()
    assert published == []


def test_preset_names_are_forgiving():
    assert "rose-pine" in THEME_FAMILIES


def test_rose_pine_by_display_name(theme_file):
    f, _ = theme_file
    _run(preset="Rosé Pine")
    assert _saved(f)["preset"] == "rose-pine"


def test_bound_for_the_lead_agent():
    from tools.lg_tools import get_all_tools

    assert "set_theme" in {t.name for t in get_all_tools()}
