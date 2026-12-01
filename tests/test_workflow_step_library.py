"""Workflows step library (§6): storage in step-library.json + the /library routes."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import plugins.workflows as wf
from plugins.workflows.registry import WorkflowRegistry
from plugins.workflows.step_library import LIBRARY_FILE, StepLibrary, validate_step
from runtime.state import STATE

BASE = "/api/plugins/workflows"


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    monkeypatch.setattr(wf.sdk, "config", lambda: SimpleNamespace(
        workflow_dir=str(tmp_path), subagent_max_concurrency=2,
    ))
    reg = WorkflowRegistry([str(tmp_path)], writable_dir=str(tmp_path))
    monkeypatch.setattr(wf, "_build_registry", lambda dirs: reg)
    monkeypatch.setattr(STATE, "workflow_registry", None)
    monkeypatch.setattr(STATE, "workflow_run", None)
    app = FastAPI()
    wf.register(SimpleNamespace(
        config={}, register_tools=lambda tools: None,
        register_workflow_dir=lambda path: None,
        register_router=lambda router, prefix: app.include_router(router, prefix=prefix),
        emit=lambda topic, data: None,
    ))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, root=tmp_path, reg=reg)


async def test_save_strips_graph_keys_and_list_returns_entry(harness):
    step = {
        "id": "summarize", "depends_on": ["gather"],
        "when": {"step": "check", "is": True},
        "subagent": "researcher", "prompt": "summarize {{steps.gather.output}} for {{inputs.topic}}",
        "gate": "human", "timeout": 30,
        "outputs": [{"name": "summary", "type": "text"}],
    }
    res = await harness.client.post(f"{BASE}/library", json={
        "name": "summarize", "description": "Summarize the prior step", "step": step,
    })
    assert res.status_code == 200, res.text
    entry = res.json()
    assert entry == {
        "name": "summarize", "description": "Summarize the prior step",
        "step": {
            "subagent": "researcher", "prompt": step["prompt"],
            "outputs": [{"name": "summary", "type": "text"}], "gate": "human", "timeout": 30,
        },
    }
    on_disk = json.loads((harness.root / LIBRARY_FILE).read_text())
    assert on_disk == {"steps": [entry]}
    assert not [p for p in harness.root.iterdir() if p.name.endswith(".tmp")]

    listed = (await harness.client.get(f"{BASE}/library")).json()
    assert listed == {"steps": [entry]}


async def test_same_name_replaces_in_place_and_delete_removes(harness):
    c = harness.client
    for name, prompt in (("a", "one"), ("b", "two"), ("a", "three")):
        res = await c.post(f"{BASE}/library", json={"name": name, "step": {"subagent": "researcher", "prompt": prompt}})
        assert res.status_code == 200, res.text
    steps = (await c.get(f"{BASE}/library")).json()["steps"]
    assert [(e["name"], e["step"]["prompt"], e["description"]) for e in steps] == [("a", "three", ""), ("b", "two", "")]

    assert (await c.delete(f"{BASE}/library/a")).json() == {"deleted": True}
    assert (await c.delete(f"{BASE}/library/a")).json() == {"deleted": False}
    assert [e["name"] for e in (await c.get(f"{BASE}/library")).json()["steps"]] == ["b"]


@pytest.mark.parametrize("body", [
    {"name": "nocode", "step": {"kind": "code"}},
    {"name": "badkind", "step": {"kind": "teleport"}},
    {"name": "noprompt", "step": {"subagent": "researcher"}},
    {"name": "ghost", "step": {"subagent": "ghost", "prompt": "x"}},
    {"name": "notdict", "step": "prompt"},
    {"name": "1bad", "step": {"subagent": "researcher", "prompt": "x"}},
    {"name": "x" * 65, "step": {"subagent": "researcher", "prompt": "x"}},
    {"step": {"subagent": "researcher", "prompt": "x"}},
])
async def test_invalid_step_or_name_is_400_and_not_saved(harness, body):
    res = await harness.client.post(f"{BASE}/library", json=body)
    assert res.status_code == 400, res.text
    assert (await harness.client.get(f"{BASE}/library")).json() == {"steps": []}


def test_validate_step_ignores_only_unresolved_references():
    # References to neighbours / recipe inputs can't resolve in a lone step.
    assert validate_step({
        "kind": "code", "code": "result = 1",
        "inputs": {"x": "{{steps.prev.output}}"}, "timeout": "{{inputs.limit}}",
    }) == []
    assert validate_step({"subagent": "r", "prompt": "{{steps.prev.outputs.answer}} {{inputs.q}}"}) == []
    # Structural errors still surface.
    assert validate_step({"kind": "code"}) == ["step 'library_step': missing 'code'"]
    assert validate_step({"subagent": "r", "prompt": "x", "gate": "robot"})
    assert validate_step({"subagent": "r", "prompt": "x", "timeout": -1})


async def test_library_routes_do_not_shadow_a_recipe_named_library(harness):
    c = harness.client
    harness.reg.save({"name": "library", "steps": [{"id": "s", "subagent": "researcher", "prompt": "hi"}]})
    res = await c.get(f"{BASE}/library/recipe")
    assert res.status_code == 200, res.text
    assert res.json()["recipe"]["name"] == "library"
    # The library listing is still the step library, not the recipe.
    assert (await c.get(f"{BASE}/library")).json() == {"steps": []}
    # Deleting the recipe still reaches `/{name}`.
    assert (await c.delete(f"{BASE}/library")).json() == {"deleted": True}


async def test_unreadable_library_file_is_not_overwritten(harness):
    path = harness.root / LIBRARY_FILE
    path.write_text("{not json")
    assert (await harness.client.get(f"{BASE}/library")).json() == {"steps": []}
    res = await harness.client.post(f"{BASE}/library", json={"name": "a", "step": {"subagent": "researcher", "prompt": "x"}})
    assert res.status_code == 409
    assert path.read_text() == "{not json"


def test_store_round_trip(tmp_path):
    lib = StepLibrary(tmp_path)
    assert lib.list() == []
    lib.save("s1", {"id": "x", "kind": "condition", "expr": "{{steps.a.output}} == 'y'", "when": {}})
    assert lib.list() == [{"name": "s1", "description": "", "step": {"kind": "condition", "expr": "{{steps.a.output}} == 'y'"}}]
    assert lib.delete("s1") is True
    assert lib.list() == []
