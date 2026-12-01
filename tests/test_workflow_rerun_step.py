"""Rerun a selected step through the Studio API while reusing other outputs."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import plugins.workflows as wf
from plugins.workflows.run_state import WorkflowRunStore
from runtime.state import STATE

RECIPE = {
    "name": "chain",
    "inputs": [{"name": "topic", "required": True}],
    "steps": [
        {"id": "first", "subagent": "researcher", "prompt": "{{inputs.topic}}"},
        {"id": "middle", "subagent": "researcher", "depends_on": ["first"],
         "prompt": "middle {{steps.first.output}}"},
        {"id": "last", "subagent": "researcher", "depends_on": ["middle"],
         "prompt": "last {{steps.middle.output}}"},
    ],
    "output": "{{steps.last.output}}",
}
BASE = "/api/plugins/workflows"


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    recipe = deepcopy(RECIPE)
    calls, events = [], []

    async def run_subagent(subagent, prompt, description="", **kwargs):
        calls.append((description.rsplit(":", 1)[-1], prompt))
        return f"new {prompt}"

    monkeypatch.setattr(wf.sdk, "run_subagent", run_subagent)
    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    monkeypatch.setattr(wf.sdk, "config", lambda: SimpleNamespace(
        workflow_dir=str(tmp_path), subagent_max_concurrency=2,
    ))
    reg = SimpleNamespace(get=lambda name: recipe if name == recipe["name"] else None)
    monkeypatch.setattr(wf, "_build_registry", lambda dirs: reg)
    monkeypatch.setattr(STATE, "workflow_registry", None)
    monkeypatch.setattr(STATE, "workflow_run", None)
    app = FastAPI()
    wf.register(SimpleNamespace(
        config={}, register_tools=lambda tools: None,
        register_workflow_dir=lambda path: None,
        register_router=lambda router, prefix: app.include_router(router, prefix=prefix),
        emit=lambda topic, data: events.append((topic, data)),
    ))
    store = WorkflowRunStore(tmp_path / ".runs")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield SimpleNamespace(client=client, store=store, recipe=recipe, calls=calls, events=events)
        finally:
            await asyncio.gather(*list(wf._BG_TASKS))


@pytest.mark.parametrize("status,branched", [("done", False), ("failed", False), ("cancelled", True)])
async def test_rerun_seeds_unaffected_steps_and_dispatches_downstream(harness, status, branched):
    h = harness
    if branched:
        # Dependents may precede their dependencies in a valid recipe's list.
        h.recipe["steps"].reverse()
        h.recipe["steps"].extend([
            {"id": "sibling", "subagent": "researcher", "depends_on": ["first"], "prompt": "sibling"},
            {"id": "branch", "subagent": "researcher", "depends_on": ["middle"], "prompt": "branch"},
        ])
    source_id = h.store.start("chain", {"topic": "topic"}, steps=h.recipe["steps"])
    h.store.begin_receipts(h.recipe["steps"])
    for step in h.recipe["steps"]:
        h.store.step_started(step["id"], prompt="original")
        h.store.step_review_context(step["id"], {"status": "unknown"})
        h.store.step_done(step["id"], f"old {step['id']}")
    h.store.finish(status)
    original = h.store.load(source_id)

    response = await h.client.post(f"{BASE}/runs/{source_id}/rerun", json={"step_id": "middle"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["started"] is True
    assert result["source_run_id"] == source_id
    assert result["run_id"] != source_id
    expected = {"middle", "last", "branch"} if branched else {"middle", "last"}
    assert set(result["rerun"]) == expected
    await asyncio.gather(*list(wf._BG_TASKS))

    record = h.store.load(result["run_id"])
    assert record["status"] == "done"
    assert record["inputs"] == {"topic": "topic"}
    assert set(dict(h.calls)) == expected
    assert dict(h.calls)["middle"] == "middle old first"
    assert dict(h.calls)["last"] == "last new middle old first"
    for sid in {"first", "sibling"} if branched else {"first"}:
        assert record["step_outputs"][sid] == f"old {sid}"
        assert record["step_meta"][sid]["status"] == "seeded"
        receipt = record["review_context"]["steps"][sid]
        assert receipt["status"] == "not_executed"
        assert receipt["origin"]["run_id"] == source_id
    assert h.store.load(source_id) == original
    assert h.events == [("run-finished", {
        "run_id": result["run_id"], "recipe": "chain", "status": "done",
    })]


@pytest.mark.parametrize("status,step_id", [
    ("running", "middle"), ("paused", "middle"), ("done", "unknown"),
    ("done", None), ("done", ["middle"]),
])
async def test_invalid_rerun_leaves_source_unchanged(harness, status, step_id):
    h = harness
    source_id = h.store.start("chain", {"topic": "topic"})
    if status == "paused":
        h.store.pause("middle")
    elif status != "running":
        h.store.finish(status)
    original = h.store.load(source_id)
    response = await h.client.post(f"{BASE}/runs/{source_id}/rerun", json={"step_id": step_id})
    assert response.status_code == 400
    assert h.store.load(source_id) == original
    assert h.store.list_runs() == [source_id]
    assert h.calls == h.events == []


async def test_missing_source_or_recipe_does_not_start_run(harness):
    h = harness
    response = await h.client.post(f"{BASE}/runs/missing/rerun", json={"step_id": "middle"})
    assert response.status_code == 404
    source_id = h.store.start("deleted-recipe", {})
    h.store.finish("done")
    response = await h.client.post(f"{BASE}/runs/{source_id}/rerun", json={"step_id": "middle"})
    assert response.status_code == 400
    assert h.store.list_runs() == [source_id]
    assert h.calls == h.events == []
