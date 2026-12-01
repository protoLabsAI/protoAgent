"""ADR 0136 D5 — the agent's small graph-editing workflow tools beside save_workflow.

Each mutating tool loads a saved recipe, edits a copy, validates it and saves only when
valid; the result is read back through get_workflow (the agent's own view of the recipe).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

EDIT_TOOLS = (
    "add_workflow_step",
    "update_workflow_step",
    "remove_workflow_step",
    "connect_workflow_steps",
    "disconnect_workflow_steps",
)


class _CapturingReg:
    def __init__(self):
        self.tools = {}

    def register_tools(self, tools):
        self.tools.update({t.name: t for t in tools})

    def register_workflow_dir(self, d):
        pass

    def register_router(self, router, prefix=None):
        pass


@pytest.fixture
def tools(tmp_path, monkeypatch):
    import plugins.workflows as wf
    import runtime.state as rs

    async def run_subagent(*_a, **_k):  # never dispatched by the edit tools
        raise AssertionError("graph-editing tools must not run subagents")

    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher", "writer"})
    monkeypatch.setattr(wf.sdk, "run_subagent", run_subagent)
    monkeypatch.setattr(
        wf.sdk,
        "config",
        lambda: SimpleNamespace(subagent_max_concurrency=2, workflow_dir=str(tmp_path / "writable")),
    )
    monkeypatch.setattr(rs.STATE, "workflow_registry", None, raising=False)
    monkeypatch.setattr(rs.STATE, "workflow_run", None, raising=False)
    monkeypatch.setattr(rs.STATE, "plugin_workflow_dirs", [], raising=False)
    reg = _CapturingReg()
    wf.register(reg)
    return reg.tools


BASE_STEPS = [
    {"id": "gather", "subagent": "researcher", "prompt": "research {{inputs.topic}}"},
    {
        "id": "write",
        "subagent": "writer",
        "depends_on": ["gather"],
        "prompt": "write up:\n{{steps.gather.output}}",
    },
]


async def _save(tools, steps=BASE_STEPS, name="brief"):
    out = await tools["save_workflow"].ainvoke(
        {
            "name": name,
            "description": "research then write",
            "steps": steps,
            "inputs": [{"name": "topic", "required": True}],
        }
    )
    assert out.startswith("Saved workflow"), out


async def _recipe(tools, name="brief") -> dict:
    return yaml.safe_load(await tools["get_workflow"].ainvoke({"name": name}))


def _step(recipe: dict, sid: str) -> dict:
    return next(s for s in recipe["steps"] if s["id"] == sid)


async def test_tools_are_registered_without_read_access_metadata(tools):
    """Subagents inherit only `access: read` plugin tools (ADR 0117) — like run_workflow,
    none of the workflow tools may carry it, so a subagent never receives them."""
    from graph.tool_access import is_read_tool

    for name in ("get_workflow", *EDIT_TOOLS, "run_workflow", "save_workflow"):
        assert name in tools
        assert not is_read_tool(tools[name])


async def test_get_workflow_returns_yaml_or_names_available(tools):
    await _save(tools)
    recipe = await _recipe(tools)
    assert recipe["name"] == "brief"
    assert [s["id"] for s in recipe["steps"]] == ["gather", "write"]

    missing = await tools["get_workflow"].ainvoke({"name": "nope"})
    assert "No workflow named 'nope'" in missing and "brief" in missing


async def test_add_step_merges_after_into_depends_on(tools):
    await _save(tools)
    out = await tools["add_workflow_step"].ainvoke(
        {
            "name": "brief",
            "step": {
                "id": "review",
                "subagent": "writer",
                "prompt": "review {{steps.write.output}}",
                "depends_on": ["write"],
            },
            "after": ["gather", "write"],
        }
    )
    assert out == "Saved workflow 'brief' (3 step(s))."
    assert _step(await _recipe(tools), "review")["depends_on"] == ["write", "gather"]


async def test_add_step_accepts_code_and_condition_kinds_with_when_and_outputs(tools):
    await _save(tools)
    cond = {"id": "check", "kind": "condition", "expr": "{{steps.gather.output}}"}
    assert "Saved" in await tools["add_workflow_step"].ainvoke({"name": "brief", "step": cond, "after": ["gather"]})
    code = {
        "id": "count",
        "kind": "code",
        "code": "print(1)",
        "outputs": [{"name": "n", "type": "text"}],
        "when": {"step": "check", "is": True},
    }
    out = await tools["add_workflow_step"].ainvoke({"name": "brief", "step": code, "after": ["check"]})
    assert out == "Saved workflow 'brief' (4 step(s)).", out
    saved = _step(await _recipe(tools), "count")
    assert saved["kind"] == "code" and saved["when"] == {"step": "check", "is": True}
    assert saved["outputs"] == [{"name": "n", "type": "text"}]


async def test_add_step_with_unknown_dependency_is_not_saved(tools):
    await _save(tools)
    out = await tools["add_workflow_step"].ainvoke(
        {"name": "brief", "step": {"id": "x", "subagent": "writer", "prompt": "p"}, "after": ["ghost"]}
    )
    assert out.startswith("Not saved — ") and "depends_on unknown step 'ghost'" in out
    assert len((await _recipe(tools))["steps"]) == 2


async def test_edit_of_missing_workflow_names_available(tools):
    await _save(tools)
    out = await tools["connect_workflow_steps"].ainvoke({"name": "nope", "from_step": "a", "to_step": "b"})
    assert "No workflow named 'nope'" in out and "brief" in out


async def test_update_step_merges_and_none_removes(tools):
    await _save(tools)
    out = await tools["update_workflow_step"].ainvoke(
        {"name": "brief", "step_id": "write", "changes": {"prompt": "draft {{steps.gather.output}}", "gate": "human"}}
    )
    assert out == "Saved workflow 'brief' (2 step(s)).", out
    step = _step(await _recipe(tools), "write")
    assert step["prompt"] == "draft {{steps.gather.output}}" and step["gate"] == "human"
    assert step["subagent"] == "writer"  # untouched fields survive the shallow merge

    await tools["update_workflow_step"].ainvoke({"name": "brief", "step_id": "write", "changes": {"gate": None}})
    assert "gate" not in _step(await _recipe(tools), "write")


async def test_update_step_refuses_id_change(tools):
    await _save(tools)
    out = await tools["update_workflow_step"].ainvoke(
        {"name": "brief", "step_id": "write", "changes": {"id": "compose"}}
    )
    assert out.startswith("Not saved — ") and "id cannot be changed" in out
    assert [s["id"] for s in (await _recipe(tools))["steps"]] == ["gather", "write"]


async def test_update_step_that_breaks_template_is_not_saved(tools):
    await _save(tools)
    out = await tools["update_workflow_step"].ainvoke(
        {"name": "brief", "step_id": "write", "changes": {"prompt": "{{steps.missing.output}}"}}
    )
    assert out.startswith("Not saved — ") and "unknown step 'missing'" in out
    assert _step(await _recipe(tools), "write")["prompt"].startswith("write up:")


async def test_remove_step_drops_it_from_other_depends_on(tools):
    steps = [
        *BASE_STEPS,
        {"id": "side", "subagent": "researcher", "prompt": "side work"},
        {"id": "final", "subagent": "writer", "depends_on": ["side", "write"], "prompt": "{{steps.write.output}}"},
    ]
    await _save(tools, steps)
    out = await tools["remove_workflow_step"].ainvoke({"name": "brief", "step_id": "side"})
    assert out == "Saved workflow 'brief' (3 step(s)).", out
    recipe = await _recipe(tools)
    assert [s["id"] for s in recipe["steps"]] == ["gather", "write", "final"]
    assert _step(recipe, "final")["depends_on"] == ["write"]


async def test_remove_step_still_referenced_by_template_is_not_saved(tools):
    await _save(tools)
    out = await tools["remove_workflow_step"].ainvoke({"name": "brief", "step_id": "gather"})
    assert out.startswith("Not saved — ") and "unknown step 'gather'" in out
    assert len((await _recipe(tools))["steps"]) == 2


async def test_remove_step_still_referenced_by_when_is_not_saved(tools):
    steps = [
        {"id": "check", "kind": "condition", "expr": "yes"},
        {
            "id": "act",
            "subagent": "writer",
            "prompt": "go",
            "depends_on": ["check"],
            "when": {"step": "check", "is": True},
        },
    ]
    await _save(tools, steps)
    out = await tools["remove_workflow_step"].ainvoke({"name": "brief", "step_id": "check"})
    assert out.startswith("Not saved — ") and "when" in out
    assert [s["id"] for s in (await _recipe(tools))["steps"]] == ["check", "act"]


async def test_connect_adds_edge_once_and_cycle_is_refused(tools):
    steps = [*BASE_STEPS, {"id": "extra", "subagent": "researcher", "prompt": "more"}]
    await _save(tools, steps)
    for _ in range(2):  # second connect is a no-op, not a duplicate
        out = await tools["connect_workflow_steps"].ainvoke({"name": "brief", "from_step": "extra", "to_step": "write"})
        assert out == "Saved workflow 'brief' (3 step(s)).", out
    assert _step(await _recipe(tools), "write")["depends_on"] == ["gather", "extra"]

    cyc = await tools["connect_workflow_steps"].ainvoke({"name": "brief", "from_step": "write", "to_step": "gather"})
    assert cyc.startswith("Not saved — ") and "cycle" in cyc
    assert "depends_on" not in _step(await _recipe(tools), "gather")


async def test_disconnect_removes_edge(tools):
    steps = [*BASE_STEPS, {"id": "extra", "subagent": "researcher", "prompt": "more"}]
    steps[1] = {**steps[1], "depends_on": ["gather", "extra"]}
    await _save(tools, steps)
    out = await tools["disconnect_workflow_steps"].ainvoke({"name": "brief", "from_step": "extra", "to_step": "write"})
    assert out == "Saved workflow 'brief' (3 step(s)).", out
    assert _step(await _recipe(tools), "write")["depends_on"] == ["gather"]

    # An edge that isn't there is reported rather than silently "saved".
    absent = await tools["disconnect_workflow_steps"].ainvoke(
        {"name": "brief", "from_step": "extra", "to_step": "write"}
    )
    assert absent.startswith("Not saved — ") and "does not depend on 'extra'" in absent


async def test_editing_a_bundled_recipe_saves_a_writable_copy(tmp_path, monkeypatch, tools):
    import runtime.state as rs

    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "pack.yaml").write_text(
        yaml.safe_dump(
            {"name": "pack", "description": "d", "version": 1, "steps": BASE_STEPS[:1], "inputs": [{"name": "topic"}]}
        )
    )
    monkeypatch.setattr(rs.STATE, "plugin_workflow_dirs", [str(bundled)], raising=False)
    out = await tools["add_workflow_step"].ainvoke(
        {"name": "pack", "step": {"id": "w", "subagent": "writer", "prompt": "w"}, "after": ["gather"]}
    )
    assert out == "Saved workflow 'pack' (2 step(s)).", out
    assert len(yaml.safe_load((bundled / "pack.yaml").read_text())["steps"]) == 1  # bundled file untouched
    assert (tmp_path / "writable" / "pack.yaml").exists()
    assert [s["id"] for s in (await _recipe(tools, "pack"))["steps"]] == ["gather", "w"]
