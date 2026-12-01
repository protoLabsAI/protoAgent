"""ADR 0136 D7 — `kind: tool` workflow steps call one agent tool through the injected
`run_tool` callback (the engine) and execute_code's `execute_code.call_tool` service (the plugin).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import plugins.workflows as wf
from plugins.workflows.engine import execute_workflow, validate_recipe
from plugins.workflows.step_library import clean_step
from plugins.workflows.step_library import validate_step as validate_library_step
from plugins.workflows.run_state import STATUS_DONE, STATUS_FAILED, STATUS_PAUSED, WorkflowRunStore


def _recipe(**tool_step_extra) -> dict:
    return {
        "name": "search",
        "inputs": [{"name": "topic"}],
        "steps": [
            {"id": "find", "kind": "tool", "tool": "web_search", "args": {"query": "{{inputs.topic}}"}, **tool_step_extra},
            {"id": "report", "subagent": "researcher", "depends_on": ["find"], "prompt": "found={{steps.find.output}}"},
        ],
        "output": "{{steps.report.output}}",
    }


async def _echo_step(_subagent, prompt, _sid, **_kw):
    return prompt


def _recording_tool(calls: list):
    async def run_tool(tool, args, sid):
        calls.append((tool, args, sid))
        return f"{tool}:{json.dumps(args, sort_keys=True)}"

    return run_tool


def test_tool_step_rendered_args_feed_a_later_step():
    calls: list = []
    result = asyncio.run(execute_workflow(
        _recipe(), {"topic": "otters"}, run_step=_echo_step, run_tool=_recording_tool(calls),
    ))
    assert calls == [("web_search", {"query": "otters"}, "find")]
    assert result["failed"] == []
    assert result["output"] == 'found=web_search:{"query": "otters"}'


def test_whole_reference_args_keep_native_types_and_mixed_text_renders():
    payload = {"filters": {"site": "example.org"}, "limit": 3}
    recipe = {
        "name": "typed",
        "inputs": [{"name": "topic"}],
        "steps": [
            {"id": "plan", "subagent": "researcher", "prompt": "unused",
             "outputs": [{"name": "opts", "type": "json"}]},
            {"id": "find", "kind": "tool", "tool": "web_search", "depends_on": ["plan"], "args": {
                "opts": "{{steps.plan.outputs.opts}}",
                "limit": "{{ steps.plan.outputs.opts }}",
                "query": "about {{inputs.topic}}",
                "literal": "7",
            }},
        ],
    }
    calls: list = []
    result = asyncio.run(execute_workflow(
        recipe, {"topic": "otters"}, run_step=_echo_step, run_tool=_recording_tool(calls),
        seed_outputs={"plan": json.dumps({"opts": payload})},
    ))
    assert result["failed"] == []
    args = calls[0][1]
    assert args["opts"] == payload and isinstance(args["opts"], dict)
    assert args["limit"] == payload
    assert args["query"] == "about otters"
    assert args["literal"] == "7"


@pytest.mark.parametrize("run_tool, expected", [
    (None, "tool steps need the execute_code plugin"),
    ("raise", "RuntimeError: boom"),
])
def test_tool_step_failure_is_inline_and_dependents_still_run(run_tool, expected):
    async def raising(tool, args, sid):
        raise RuntimeError("boom")

    runner = {None: None, "raise": raising}[run_tool]
    result = asyncio.run(execute_workflow(_recipe(), {"topic": "x"}, run_step=_echo_step, run_tool=runner))
    assert result["failed"] == ["find"]
    assert expected in result["steps"]["find"]
    assert result["steps"]["report"].startswith("found=Error:")  # dependent still ran


def test_tool_step_timeout_degrades():
    async def hang(tool, args, sid):
        await asyncio.Event().wait()

    result = asyncio.run(execute_workflow(_recipe(timeout=0.01), {"topic": "x"}, run_step=_echo_step, run_tool=hang))
    assert result["degraded"] == ["find"] and result["failed"] == []


@pytest.mark.parametrize("patch, error", [
    ({"tool": None}, "missing 'tool'"),
    ({"tool": " "}, "missing 'tool'"),
    ({"prompt": "x"}, "takes no 'prompt'"),
    ({"subagent": "researcher"}, "takes no 'subagent'"),
    ({"code": "result = 1"}, "takes no 'code'"),
    ({"tool": "run_workflow"}, "is a workflow tool"),
    ({"tool": "add_workflow_step"}, "is a workflow tool"),
    ({"args": {"q": "{{steps.ghost.output}}"}}, "unknown step 'ghost'"),
    ({"args": {"q": "{{inputs.nope}}"}}, "unknown input 'inputs.nope'"),
    ({"args": ["q"]}, "'args' must map names"),
])
def test_validate_rejects_bad_tool_steps(patch, error):
    recipe = _recipe()
    recipe["steps"][0].update(patch)
    if patch.get("tool") is None and "tool" in patch:
        recipe["steps"][0].pop("tool")
    errors = validate_recipe(recipe)
    assert any(error in e for e in errors), errors


def test_validate_accepts_tool_step():
    assert validate_recipe(_recipe(gate="human", timeout=5, outputs=[{"name": "hits", "type": "json"}])) == []
    recipe = _recipe()
    recipe["steps"][0].pop("args")
    assert validate_recipe(recipe) == []
    # The step library keeps a tool step's body, so a saved one re-validates.
    library_step = clean_step(_recipe()["steps"][0])
    assert library_step["tool"] == "web_search" and library_step["args"] == {"query": "{{inputs.topic}}"}
    assert validate_library_step(library_step) == []


# --- plugin wiring: execute_code.call_tool service + run record + gate/resume -------


class _Reg:
    def __init__(self, recipe):
        self.recipe = recipe

    def get(self, name):
        return self.recipe if name == self.recipe["name"] else None


async def _echo_subagent(_subagent_type, prompt, **_kw):
    return prompt


def _patch_sdk(monkeypatch, service):
    calls: list[tuple] = []

    async def call_tool(name, args=None, *, session_id=""):
        calls.append((name, args, session_id))
        return service(name, args)

    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    monkeypatch.setattr(wf.sdk, "run_subagent", _echo_subagent)
    monkeypatch.setattr(wf.sdk, "config", lambda: SimpleNamespace(subagent_max_concurrency=2, workflow_dir=""))
    monkeypatch.setattr(wf.sdk, "service", lambda name: call_tool if name == "execute_code.call_tool" and service else None)
    return calls


def test_plugin_runs_tool_through_call_tool_service(tmp_path, monkeypatch):
    calls = _patch_sdk(monkeypatch, lambda name, args: {"ok": True, "output": "3 hits", "error": ""})
    store = WorkflowRunStore(tmp_path)
    result = asyncio.run(wf._execute(_Reg(_recipe()), "search", {"topic": "otters"}, run_store=store))
    assert result["output"] == "found=3 hits"
    assert calls == [("web_search", {"query": "otters"}, f"workflow:{result['run_id']}")]
    state = store.load(result["run_id"])
    assert state["status"] == STATUS_DONE
    assert state["step_meta"]["find"]["prompt_chars"] == len('web_search({"query": "otters"})')
    assert state["step_outputs"]["find"] == "3 hits"


@pytest.mark.parametrize("service, expected", [
    (None, "execute_code plugin"),
    (lambda n, a: {"ok": False, "output": "", "error": "not on the allowlist"},
     "Error: step 'find' tool web_search failed: not on the allowlist"),
])
def test_plugin_tool_failures_mark_step_failed(tmp_path, monkeypatch, service, expected):
    _patch_sdk(monkeypatch, service)
    store = WorkflowRunStore(tmp_path)
    result = asyncio.run(wf._execute(_Reg(_recipe()), "search", {"topic": "x"}, run_store=store))
    assert result["failed"] == ["find"]
    assert expected in result["steps"]["find"]
    state = store.load(result["run_id"])
    assert state["status"] == STATUS_FAILED
    assert state["step_meta"]["find"]["status"] == STATUS_FAILED
    assert state["step_meta"]["report"]["status"] == STATUS_DONE


@pytest.mark.parametrize("action, edited, query", [
    ("approve", None, "otters"),
    ("edit", 'web_search({"query": "beavers"})', "beavers"),
    ("edit", '{"query": "voles"}', "voles"),
])
def test_gated_tool_step_pauses_then_resumes(tmp_path, monkeypatch, action, edited, query):
    calls = _patch_sdk(monkeypatch, lambda name, args: {"ok": True, "output": f"hits for {args['query']}"})
    reg = _Reg(_recipe(gate="human"))
    store = WorkflowRunStore(tmp_path)
    paused = asyncio.run(wf._execute(reg, "search", {"topic": "otters"}, run_store=store))
    assert paused["paused"] is True and paused["paused_step"] == "find"
    assert calls == []  # never ran before approval
    assert store.load(paused["run_id"])["status"] == STATUS_PAUSED
    assert wf._list_paused_runs(reg, store)[0]["prompt"] == 'web_search({"query": "otters"})'

    edits = {"prompt": edited} if edited else None
    result = asyncio.run(wf._resume(reg, paused["run_id"], action, edits=edits, run_store=store))
    assert calls == [("web_search", {"query": query}, f"workflow:{paused['run_id']}")]
    assert result["failed"] == [] and result["output"] == f"found=hits for {query}"
    assert store.load(paused["run_id"])["status"] == STATUS_DONE
