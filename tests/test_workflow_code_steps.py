"""ADR 0136 D3 — `kind: code` workflow steps run Python through the injected `run_code`
callback (the engine) and the execute_code plugin's `execute_code.run` service (the plugin).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import plugins.workflows as wf
from plugins.workflows.engine import execute_workflow, validate_recipe
from plugins.workflows.run_state import STATUS_DONE, STATUS_FAILED, STATUS_PAUSED, WorkflowRunStore

SUM_CODE = "result = {'total': inputs['a'] + inputs['b']}"


def _recipe(**code_step_extra) -> dict:
    return {
        "name": "sum",
        "inputs": [{"name": "a"}, {"name": "b"}],
        "steps": [
            {
                "id": "add",
                "kind": "code",
                "code": SUM_CODE,
                "inputs": {"a": "{{inputs.a}}", "b": "{{inputs.b}}"},
                "outputs": [{"name": "total", "type": "json"}],
                **code_step_extra,
            },
            {"id": "report", "subagent": "researcher", "depends_on": ["add"], "prompt": "total={{steps.add.outputs.total}}"},
        ],
        "output": "{{steps.report.output}}",
    }


async def _echo_step(_subagent, prompt, _sid, **_kw):
    return prompt


async def _fake_run_code(code, inputs, sid):
    """Stand-in for execute_code: evaluates the script with inputs unchanged."""
    scope = {"inputs": inputs}
    exec(code, scope)  # noqa: S102 — trusted test fixture
    return json.dumps(scope["result"])


def test_code_step_typed_output_feeds_a_later_step():
    result = asyncio.run(execute_workflow(_recipe(), {"a": 2, "b": 3}, run_step=_echo_step, run_code=_fake_run_code))
    assert result["failed"] == []
    assert result["outputs"]["add"] == {"total": 5}
    assert result["output"] == "total=5"


@pytest.mark.parametrize("value", [2, 1.5, {"nested": [1, False, None]}, [1, "two"], True, None, "001", "true"])
def test_code_inputs_preserve_reference_types_and_render_mixed_text(value):
    recipe = {
        "name": "types",
        "inputs": [{"name": "value"}],
        "steps": [
            {"id": "source", "subagent": "researcher", "prompt": "unused",
             "outputs": [{"name": "value", "type": "json"}]},
            {"id": "code", "kind": "code", "depends_on": ["source"],
             "code": "result = inputs", "inputs": {
                 "direct": "{{ inputs.value }}",
                 "typed": "{{steps.source.outputs.value}}",
                 "raw": "{{steps.source.output}}",
                 "mixed": "value={{steps.source.outputs.value}}",
                 "literal": "123",
             }},
        ],
    }
    raw = json.dumps({"value": value})
    result = asyncio.run(execute_workflow(
        recipe, {"value": value}, run_step=_echo_step, run_code=_fake_run_code,
        seed_outputs={"source": raw},
    ))
    assert result["failed"] == []
    rendered = json.loads(result["steps"]["code"])
    assert rendered == {
        "direct": value, "typed": value, "raw": raw,
        "mixed": "value=" + (value if isinstance(value, str) else json.dumps(value)),
        "literal": "123",
    }
    assert type(rendered["direct"]) is type(value)
    assert type(rendered["typed"]) is type(value)


@pytest.mark.parametrize(
    "run_code, expected",
    [
        (None, "execute_code plugin"),
        ("raise", "RuntimeError: boom"),
        ("bad-json", "require a JSON object"),
    ],
)
def test_code_step_failure_is_inline_and_dependents_still_run(run_code, expected):
    async def raising(code, inputs, sid):
        raise RuntimeError("boom")

    async def bad_json(code, inputs, sid):
        return "not json"

    runner = {None: None, "raise": raising, "bad-json": bad_json}[run_code]
    result = asyncio.run(execute_workflow(_recipe(), {"a": 1, "b": 1}, run_step=_echo_step, run_code=runner))
    assert result["failed"] == ["add"]
    assert expected in result["steps"]["add"]
    assert result["steps"]["report"].startswith("total=Error:")  # dependent still ran


def test_code_step_timeout_degrades():
    async def hang(code, inputs, sid):
        await asyncio.Event().wait()

    result = asyncio.run(execute_workflow(_recipe(timeout=0.01), {"a": 1, "b": 1}, run_step=_echo_step, run_code=hang))
    assert result["degraded"] == ["add"] and result["failed"] == []


@pytest.mark.parametrize(
    "patch, error",
    [
        ({"code": ""}, "missing 'code'"),
        ({"code": None}, "missing 'code'"),
        ({"prompt": "x"}, "takes no 'prompt'"),
        ({"subagent": "researcher"}, "takes no 'subagent'"),
        ({"inputs": {"a": "{{steps.ghost.output}}"}}, "unknown step 'ghost'"),
        ({"inputs": {"a": "{{inputs.nope}}"}}, "unknown input 'inputs.nope'"),
        ({"inputs": ["a"]}, "'inputs' must map names"),
    ],
)
def test_validate_rejects_bad_code_steps(patch, error):
    recipe = _recipe()
    recipe["steps"][0].update(patch)
    errors = validate_recipe(recipe)
    assert any(error in e for e in errors), errors


def test_validate_accepts_code_step():
    assert validate_recipe(_recipe(gate="human", timeout=5)) == []


# --- plugin wiring: execute_code.run service + run record + gate/resume ------------


class _Reg:
    def __init__(self, recipe):
        self.recipe = recipe

    def get(self, name):
        return self.recipe if name == self.recipe["name"] else None


async def _echo_subagent(_subagent_type, prompt, **_kw):
    return prompt


def _patch_sdk(monkeypatch, service):
    calls: list[tuple] = []

    async def run(code, *, inputs=None, session_id="", timeout=None):
        calls.append((code, inputs, session_id))
        return service(code, inputs)

    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    monkeypatch.setattr(wf.sdk, "run_subagent", _echo_subagent)
    monkeypatch.setattr(wf.sdk, "config", lambda: SimpleNamespace(subagent_max_concurrency=2, workflow_dir=""))
    monkeypatch.setattr(wf.sdk, "service", lambda name: run if name == "execute_code.run" and service else None)
    return calls


def test_plugin_runs_code_through_execute_code_service(tmp_path, monkeypatch):
    calls = _patch_sdk(monkeypatch, lambda code, inputs: {"ok": True, "stdout": "", "result": {"total": 7}})
    store = WorkflowRunStore(tmp_path)
    result = asyncio.run(wf._execute(_Reg(_recipe()), "sum", {"a": 3, "b": 4}, run_store=store))
    assert result["output"] == "total=7"
    assert calls == [(SUM_CODE, {"a": 3, "b": 4}, f"workflow:{result['run_id']}")]
    state = store.load(result["run_id"])
    assert state["status"] == STATUS_DONE
    assert state["step_meta"]["add"]["prompt_chars"] == len(SUM_CODE)
    assert state["step_outputs"]["add"] == json.dumps({"total": 7})


@pytest.mark.parametrize(
    "service, expected",
    [
        (None, "execute_code plugin"),
        (lambda c, i: {"ok": False, "stdout": "", "result": None, "error": "NameError: x"}, "Error: step 'add' code failed: NameError: x"),
    ],
)
def test_plugin_code_failures_mark_step_failed(tmp_path, monkeypatch, service, expected):
    _patch_sdk(monkeypatch, service)
    store = WorkflowRunStore(tmp_path)
    result = asyncio.run(wf._execute(_Reg(_recipe()), "sum", {"a": 1, "b": 2}, run_store=store))
    assert result["failed"] == ["add"]
    assert expected in result["steps"]["add"]
    state = store.load(result["run_id"])
    assert state["status"] == STATUS_FAILED
    assert state["step_meta"]["add"]["status"] == STATUS_FAILED
    assert state["step_meta"]["report"]["status"] == STATUS_DONE


def test_plugin_stdout_is_output_when_no_result(tmp_path, monkeypatch):
    recipe = _recipe()
    recipe["steps"][0].pop("outputs")
    recipe["steps"][1]["prompt"] = "got {{steps.add.output}}"
    _patch_sdk(monkeypatch, lambda c, i: {"ok": True, "stdout": "hello\n", "result": None})
    result = asyncio.run(wf._execute(_Reg(recipe), "sum", {"a": 1, "b": 2}, run_store=WorkflowRunStore(tmp_path)))
    assert result["output"] == "got hello\n"


@pytest.mark.parametrize("action, code, total", [
    ("approve", SUM_CODE, 9),
    ("edit", "result = {'total': inputs['a'] * inputs['b']}", 20),
])
def test_gated_code_step_pauses_then_resumes(tmp_path, monkeypatch, action, code, total):
    def service(code, inputs):
        scope = {"inputs": inputs}
        exec(code, scope)  # noqa: S102 — trusted test fixture
        return {"ok": True, "result": scope["result"]}

    calls = _patch_sdk(monkeypatch, service)
    reg = _Reg(_recipe(gate="human"))
    store = WorkflowRunStore(tmp_path)
    paused = asyncio.run(wf._execute(reg, "sum", {"a": 4, "b": 5}, run_store=store))
    assert paused["paused"] is True and paused["paused_step"] == "add"
    assert calls == []  # never ran before approval
    assert store.load(paused["run_id"])["status"] == STATUS_PAUSED
    assert wf._list_paused_runs(reg, store)[0]["prompt"] == SUM_CODE

    result = asyncio.run(wf._resume(reg, paused["run_id"], action, edits={"prompt": code}, run_store=store))
    assert calls == [(code, {"a": 4, "b": 5}, f"workflow:{paused['run_id']}")]
    assert result["failed"] == [] and result["output"] == f"total={total}"
    assert store.load(paused["run_id"])["status"] == STATUS_DONE
