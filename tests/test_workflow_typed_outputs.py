"""Named step outputs through validation, execution, and gate/resume rendering."""

import json
from pathlib import Path

import pytest
import yaml

from plugins.workflows import _rendered_gate_prompt
from plugins.workflows.engine import execute_workflow, validate_recipe


def recipe():
    return {
        "name": "typed",
        "steps": [
            {"id": "a", "subagent": "researcher", "prompt": "produce",
             "outputs": [{"name": "score", "type": "json"}]},
            {"id": "b", "subagent": "researcher", "depends_on": ["a"],
             "prompt": "{{steps.a.outputs.score}}"},
        ],
        "output": "{{steps.a.outputs.score}}",
    }


@pytest.mark.parametrize("value", [7, {"nested": [True, None]}, [1, 2], True, None, "text"])
@pytest.mark.parametrize("seeded", [False, True])
async def test_typed_values_render_and_preserve_raw_output(value, seeded):
    spec = recipe()
    raw = json.dumps({"score": value})
    prompts = {}

    async def run_step(agent, prompt, sid):
        prompts[sid] = prompt
        return raw if sid == "a" else prompt

    result = await execute_workflow(spec, {}, run_step=run_step, seed_outputs={"a": raw} if seeded else None)
    expected = value if isinstance(value, str) else json.dumps(value)
    assert prompts["b"] == result["output"] == expected
    assert ("a" in prompts) is not seeded
    assert result["steps"]["a"] == raw
    assert result["outputs"] == {"a": {"score": value}}
    assert result["failed"] == []
    assert result["output_steps"] == ["a"]
    assert not result["output_failed"]


async def test_last_json_fence_and_raw_reference():
    spec = recipe()
    spec["steps"][0]["outputs"].append({"name": "output", "type": "text"})
    raw = 'Earlier:\n```json\n{"score": 1}\n```\nFinal:\n```json\n{"score": 7, "output": "ok"}\n```'
    spec["steps"][1]["prompt"] = "{{steps.a.outputs.score}} / {{steps.a.outputs.output}} / {{steps.a.output}}"

    async def run_step(agent, prompt, sid):
        return raw if sid == "a" else prompt

    assert validate_recipe(spec) == []
    result = await execute_workflow(spec, {}, run_step=run_step)
    assert result["steps"]["b"] == f"7 / ok / {raw}"


@pytest.mark.parametrize("raw", ['{"other": 3}', "not JSON", "[]", '```json\n{broken}\n```'])
@pytest.mark.parametrize("seeded", [False, True])
async def test_invalid_outputs_fail_inline_and_dependents_continue(raw, seeded):
    async def run_step(agent, prompt, sid):
        return raw if sid == "a" else prompt

    result = await execute_workflow(recipe(), {}, run_step=run_step, seed_outputs={"a": raw} if seeded else None)
    assert result["failed"] == ["a"]
    assert result["outputs"] == {}
    assert result["steps"]["b"] == result["steps"]["a"] == result["output"]
    assert "Error:" in result["output"] and "score" in result["output"]
    assert result["output_failed"]


@pytest.mark.parametrize("outputs", [None, {}, "score", ["score"], [{"name": "score"}],
    [{"name": "1bad", "type": "json"}], [{"name": "bad-name", "type": "json"}],
    [{"name": [], "type": "json"}], [{"name": "score", "type": "number"}],
    [{"name": "score", "type": "json"}, {"name": "score", "type": "text"}]])
def test_invalid_output_declarations(outputs):
    spec = recipe()
    spec["steps"][0]["outputs"] = outputs
    assert any("step 'a'" in error for error in validate_recipe(spec))


@pytest.mark.parametrize("sid,name", [("a", "missing"), ("ghost", "score")])
def test_undeclared_output_reference(sid, name):
    spec = recipe()
    spec["output"] = f"{{{{steps.{sid}.outputs.{name}}}}}"
    assert any(sid in error and name in error for error in validate_recipe(spec))


async def test_gate_preview_and_resume_use_same_typed_values():
    spec = recipe()
    spec["steps"][1]["gate"] = "human"
    saved = {}

    def pause(sid, done):
        saved.update(pending_step=sid, step_outputs=dict(done), inputs={})

    async def run_step(agent, prompt, sid):
        return '{"score": 7}' if sid == "a" else prompt

    paused = await execute_workflow(spec, {}, run_step=run_step,
                                    gate_check=lambda step: "pause" if step.get("gate") else None, pause_fn=pause)
    assert paused["outputs"] == {"a": {"score": 7}}
    preview = _rendered_gate_prompt(spec, saved)
    resumed = await execute_workflow(spec, {}, run_step=run_step, seed_outputs=saved["step_outputs"])
    assert preview == resumed["steps"]["b"] == "7"
    rejected = await execute_workflow(spec, {}, run_step=run_step,
                                      seed_outputs=saved["step_outputs"], prefailed={"a": "rejected"})
    assert rejected["outputs"] == {}
    assert rejected["steps"]["b"] == "rejected"


def test_bundled_recipes_still_validate():
    for path in (Path(__file__).resolve().parents[1] / "plugins/workflows/recipes").glob("*.yaml"):
        assert validate_recipe(yaml.safe_load(path.read_text())) == [], path.name


async def test_degraded_seed_stays_degraded_on_resume():
    """A step that timed out before a gate is reseeded as its Gap text, not re-parsed into a failure."""
    import asyncio

    spec = recipe()
    spec["steps"][0]["timeout"] = 0.01
    spec["steps"][1]["gate"] = "human"
    saved = {}

    async def run_step(agent, prompt, sid):
        if sid == "a":
            await asyncio.Event().wait()  # never finishes: the step timeout fires
        return prompt

    paused = await execute_workflow(spec, {}, run_step=run_step, pause_fn=lambda sid, done: saved.update(done),
                                    gate_check=lambda step: "pause" if step.get("gate") else None)
    assert paused["degraded"] == ["a"] and paused["failed"] == []
    resumed = await execute_workflow(spec, {}, run_step=run_step, seed_outputs=saved, skip_gate={"b"})
    assert resumed["failed"] == []
    assert resumed["steps"]["b"] == saved["a"] and saved["a"].startswith("Gap:")


def _wire(monkeypatch, tmp_path, raw):
    from types import SimpleNamespace

    import plugins.workflows as wf

    async def run_subagent(subagent_type, prompt, description="", **_kwargs):
        return raw if description.endswith(":a") else prompt

    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    monkeypatch.setattr(wf.sdk, "run_subagent", run_subagent)
    monkeypatch.setattr(wf.sdk, "config", lambda: SimpleNamespace(subagent_max_concurrency=2, workflow_dir=""))

    class Reg:
        def get(self, name):
            return recipe() if name == "typed" else None

    return wf, Reg()


async def test_unusable_output_never_signals_step_success(tmp_path, monkeypatch):
    from plugins.workflows.run_state import STATUS_FAILED, WorkflowRunStore

    wf, reg = _wire(monkeypatch, tmp_path, "not JSON")
    events = []

    async def on_step(event):
        events.append((event["phase"], event["step_id"]))

    store = WorkflowRunStore(tmp_path)
    result = await wf._execute(reg, "typed", {}, on_step=on_step, run_store=store)
    assert result["failed"] == ["a"] and "score" in result["steps"]["a"]
    assert ("end", "a") not in events and ("end", "b") in events
    state = store.load(result["run_id"])
    assert state["step_meta"]["a"]["status"] == STATUS_FAILED
    assert state["outputs"] == {}


async def test_terminal_run_state_persists_typed_outputs(tmp_path, monkeypatch):
    from plugins.workflows.run_state import STATUS_DONE, WorkflowRunStore

    wf, reg = _wire(monkeypatch, tmp_path, '{"score": 7}')
    store = WorkflowRunStore(tmp_path)
    result = await wf._execute(reg, "typed", {}, run_store=store)
    state = store.load(result["run_id"])
    assert state["status"] == STATUS_DONE
    assert state["outputs"] == result["outputs"] == {"a": {"score": 7}}
    assert state["output"] == "7"


def test_gate_preview_falls_back_to_raw_text_on_unusable_output():
    spec = recipe()
    spec["steps"][1]["gate"] = "human"
    state = {"pending_step": "b", "inputs": {}, "step_outputs": {"a": "not JSON"}}
    assert _rendered_gate_prompt(spec, state) == "not JSON"
