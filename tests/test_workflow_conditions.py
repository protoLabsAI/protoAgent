"""Condition branches execute safely and retain skipped state across gates."""
import asyncio
from types import SimpleNamespace

import pytest

import plugins.workflows as wf
from plugins.workflows.engine import execute_workflow, validate_recipe
from plugins.workflows.run_state import WorkflowRunStore


def agent(sid, deps=(), **kwargs):
    return {"id": sid, "subagent": "researcher", "prompt": sid, "depends_on": list(deps), **kwargs}


def recipe(steps):
    return {"name": "conditions", "steps": steps}


@pytest.mark.parametrize("score, expected, branch", [(7, "true", "yes"), (3, "false", "no")])
def test_typed_condition_branches_and_mixed_dependencies(score, expected, branch):
    calls = {}
    steps = [
        agent("a", outputs=[{"name": "score", "type": "json"}]),
        {"id": "check", "kind": "condition", "expr": "{{steps.a.outputs.score}} >= 5",
         "depends_on": ["a"], "gate": "human"},
        agent("yes", ["check"], when={"step": "check", "is": True}, gate="human"),
        agent("no", ["check"], when={"step": "check", "is": False}),
        agent("child", ["yes"]),
        agent("join", ["yes", "no"], prompt="{{steps.yes.output}} / {{steps.no.output}}"),
    ]

    async def run(_subagent, prompt, sid):
        calls[sid] = prompt
        return '{"score": %s}' % score if sid == "a" else prompt

    gates = []
    def gate(step):
        gates.append(step["id"])

    assert validate_recipe(recipe(steps), known_subagents={"researcher"}) == []
    result = asyncio.run(execute_workflow(recipe(steps), {}, run_step=run, gate_check=gate))
    assert result["steps"]["check"] == expected
    assert "check" not in calls and "check" not in gates
    assert branch in calls
    untaken = "no" if branch == "yes" else "yes"
    assert untaken not in calls and untaken not in gates
    assert result["steps"][untaken] == f"Skipped: condition check was {expected}"
    assert result["skipped"] == (["no"] if branch == "yes" else ["yes", "child"])
    assert result["failed"] == []
    assert "Skipped: condition check was" in calls["join"]


@pytest.mark.parametrize("expr, inputs, expected", [
    ('{{inputs.text}} == "hello"', {"text": "hello"}, "true"),
    ('{{inputs.text}} == "hello"', {"text": 'hello" or True or "'}, "false"),
    ('{{inputs.flag}} and {{inputs.empty}} == None', {"flag": True, "empty": None}, "true"),
    ('1 < 2 <= 2 and 3 > 2 >= 1 and 1 != 2', {}, "true"),
    ('not (1 in [2, 3]) and "a" not in ("b", "c") or False', {}, "true"),
    ('False or False', {}, "false"),
])
def test_expression_literals_and_operators(expr, inputs, expected):
    async def never(*args):
        pytest.fail("condition dispatched a subagent")
    result = asyncio.run(execute_workflow(
        recipe([{"id": "check", "kind": "condition", "expr": expr}]), inputs, run_step=never,
        gate_check=lambda _: pytest.fail("condition consulted a gate"),
    ))
    assert result["steps"]["check"] == expected
    assert result["failed"] == []


@pytest.mark.parametrize("expr, node", [
    ("len([])", "Call"), ("'x'.upper", "Attribute"), ("secret", "Name"),
    ("[1][0]", "Subscript"), ("lambda: True", "Lambda"),
    ("True or len([])", "Call"), ("1 + 2", "BinOp"),
])
def test_disallowed_expressions_fail_inline(expr, node):
    async def never(*args):
        pytest.fail("condition dispatched a subagent")
    result = asyncio.run(execute_workflow(
        recipe([{"id": "check", "kind": "condition", "expr": expr}]), {}, run_step=never,
    ))
    assert result["failed"] == ["check"]
    assert f"disallowed node: {node}" in result["steps"]["check"]


@pytest.mark.parametrize("step, error", [
    ({"id": "bad", "kind": "condition"}, "missing 'expr'"),
    ({"id": "bad", "kind": "condition", "expr": " "}, "missing 'expr'"),
    ({"id": "bad", "kind": "other"}, "unknown kind"),
    ({"id": "bad", "kind": "subagent"}, "missing 'subagent'"),
    (agent("bad", ["a"], when={"step": "a", "is": True}), "condition step"),
    (agent("bad", when={"step": "check", "is": True}), "depends_on"),
    (agent("bad", ["check"], when={"step": "check", "is": "true"}), "boolean"),
    ({"id": "bad", "kind": "condition", "expr": "{{inputs.missing}}"}, "unknown input"),
])
def test_validation(step, error):
    errors = validate_recipe(recipe([
        agent("a"), {"id": "check", "kind": "condition", "expr": "True"}, step,
    ]))
    assert any(error in message for message in errors)


@pytest.mark.platform_sensitive
def test_skips_persist_through_pause_and_resume(tmp_path, monkeypatch):
    steps = [
        {"id": "check", "kind": "condition", "expr": "False", "gate": "human"},
        agent("skip", ["check"], when={"step": "check", "is": True}, gate="human",
              outputs=[{"name": "unused", "type": "json"}]),
        agent("gate", ["check"], gate="human"),
        agent("child", ["skip", "gate"], when={"step": "check", "is": False}),
    ]
    # child has a live dependency and sees the skipped typed-output fallback.
    steps[-1]["depends_on"].append("check")
    steps[-1]["prompt"] = "{{steps.skip.outputs.unused}}"
    config = SimpleNamespace(subagent_max_concurrency=2, workflow_dir="")
    monkeypatch.setattr(wf.sdk, "config", lambda: config)
    monkeypatch.setattr(wf.sdk, "subagent_types", lambda: {"researcher"})
    calls = []
    async def run(_subagent, prompt, **kwargs):
        calls.append(prompt)
        return prompt
    monkeypatch.setattr(wf.sdk, "run_subagent", run)
    reg = SimpleNamespace(get=lambda _: recipe(steps))
    store = WorkflowRunStore(tmp_path)
    result = asyncio.run(wf._execute(reg, "conditions", {}, run_store=store))
    assert result["paused_step"] == "gate"
    assert calls == []
    state = store.load(result["run_id"])
    assert state["skipped"] == ["skip"]
    assert state["step_meta"]["skip"]["status"] == "skipped"
    assert state["step_meta"]["check"]["status"] == "done"
    result = asyncio.run(wf._resume(reg, result["run_id"], "approve", run_store=WorkflowRunStore(tmp_path)))
    state = store.load(result["run_id"])
    assert result["failed"] == []
    assert result["skipped"] == state["skipped"] == ["skip"]
    assert calls == ["gate", "Skipped: condition check was false"]
    assert state["step_outputs"]["check"] == "false"
    assert state["step_meta"]["skip"]["status"] == "skipped"
    assert state["tool_receipts"]["steps"]["skip"]["capture_status"] == "not_executed"
    assert state["review_context"]["steps"]["check"]["status"] == "not_executed"
