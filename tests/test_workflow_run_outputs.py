"""Named output values survive run persistence, pauses, and seeding."""

import json
from types import SimpleNamespace

import pytest

import plugins.workflows as wf
from plugins.workflows.run_state import STATUS_DONE, WorkflowRunStore

pytestmark = pytest.mark.platform_sensitive


@pytest.mark.parametrize("paused", [False, True])
async def test_run_records_parsed_outputs_and_preserves_raw_text(tmp_path, monkeypatch, paused):
    values = {"report": "ready", "data": {"items": [1, True, None]}}
    raw = json.dumps(values)
    recipe = {
        "name": "named",
        "steps": [
            {"id": "produce", "subagent": "researcher", "prompt": "produce",
             "outputs": [{"name": "report", "type": "text"}, {"name": "data", "type": "json"}]},
            {"id": "consume", "subagent": "researcher", "prompt": "consume",
             "depends_on": ["produce"], **({"gate": "human"} if paused else {})},
        ],
    }

    async def run_subagent(subagent_type, prompt, *, description, **kwargs):
        return raw if description.endswith(":produce") else "consumed"

    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    monkeypatch.setattr(wf.sdk, "run_subagent", run_subagent)
    monkeypatch.setattr(wf.sdk, "config", lambda: SimpleNamespace(subagent_max_concurrency=2, workflow_dir=""))
    reg = SimpleNamespace(get=lambda name: recipe)
    result = await wf._execute(reg, "named", {}, run_store=WorkflowRunStore(tmp_path))
    reopened = WorkflowRunStore(tmp_path)
    state = reopened.load(result["run_id"])
    assert state["status"] == ("paused" if paused else "done")
    assert state["step_structured_outputs"] == {"produce": values}
    assert state["step_outputs"]["produce"] == raw
    assert ("consume" in state["step_outputs"]) is not paused
    if paused:
        await wf._resume(reg, result["run_id"], "approve", run_store=reopened)
        state = reopened.load(result["run_id"])
        assert state["status"] == "done"
        assert state["step_structured_outputs"] == {"produce": values}
        assert state["step_outputs"] == {"produce": raw, "consume": "consumed"}


@pytest.mark.parametrize("matching", [False, True])
def test_seed_keeps_only_matching_source_values(tmp_path, matching):
    store = WorkflowRunStore(tmp_path)
    source_id = store.start("named")
    store.finish(STATUS_DONE, {"steps": {"a": "raw"}, "outputs": {"a": {"value": [1]}}})
    run_id = store.start("named")
    store.seed({"a": "raw" if matching else "different"}, source_run_id=source_id)
    # A later envelope must retain the source values even without a declaration.
    store.finish(STATUS_DONE, {"outputs": {"b": {"value": False}}})
    expected = {"b": {"value": False}}
    if matching:
        expected["a"] = {"value": [1]}
    assert store.load(run_id)["step_structured_outputs"] == expected
    if matching:
        store.finish(STATUS_DONE, {"outputs": {"a": {"value": "reparsed"}}})
        assert store.load(run_id)["step_structured_outputs"] == expected


def test_legacy_record_and_untyped_steps_need_no_structured_entry(tmp_path):
    store = WorkflowRunStore(tmp_path)
    run_id = store.start("legacy")
    store.finish(STATUS_DONE, {"steps": {"plain": "text"}})
    reopened = WorkflowRunStore(tmp_path)
    state = reopened.load(run_id)
    assert "step_structured_outputs" not in state
    assert state["step_outputs"] == {"plain": "text"}
    reopened.start("seeded")
    reopened.seed(state["step_outputs"], source_run_id=run_id)
    assert "step_structured_outputs" not in reopened.load(reopened.run_id)
