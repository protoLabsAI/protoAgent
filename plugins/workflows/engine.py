"""Workflow engine — validate + execute a declarative workflow recipe.

A recipe is a dict (parsed from YAML):

    name: str
    description: str (optional)
    inputs: [{name, required?, default?}]   (optional)
    steps:  [{id, subagent, prompt, depends_on?, timeout?, outputs?: [{name, type}]}]
    output: str (optional template; default = last step's output)
    max_concurrency: int (optional; the recipe's fan-out width — see below)

Execution resolves the ``depends_on`` DAG, runs steps whose deps are satisfied
**in parallel** (bounded by a semaphore), threads each step's output into
later prompts via ``{{inputs.x}}`` / ``{{steps.id.output}}`` substitution, and
returns the rendered ``output``. The engine is decoupled from the subagent
runner via the injected ``run_step`` callback, so it's unit-testable.

Declared ``outputs`` (``text`` or ``json``) are extracted from a JSON object in
raw step text, or its last json fence. ``{{steps.id.outputs.name}}`` renders a
named field; ``{{steps.id.output}}`` continues to render the whole step text.

A step may carry an optional ``gate`` (only ``human`` is accepted for now). The
engine itself is gate-agnostic: it consults the injected ``gate_check`` callback
before dispatching each ready step, and if that returns ``"pause"`` it parks the
run (via ``pause_fn``) and returns a paused envelope instead of running the step —
so the gated step's subagent is never spawned. When ``gate_check`` is ``None`` the
loop is byte-for-byte the pre-gate path.

A ``kind: code`` step (ADR 0136 D3) carries a Python ``code`` string and an optional
``inputs: {name: template}`` mapping instead of ``subagent``/``prompt``. The engine
renders each input template and hands ``(code, rendered_inputs, step_id)`` to the
injected ``run_code`` callback — it never executes code itself. The callback's text is
treated exactly like a subagent step's output (timeouts, inline failures, typed
``outputs``); raising ``CodeStepError`` records its message verbatim as a failure.
"""

from __future__ import annotations

import ast
import asyncio
import json
import operator
import re
import time
from typing import Any, Awaitable, Callable

# {{ inputs.name }} | {{ steps.id.output }}
_REF_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")
_TYPED_REF_RE = re.compile(r"steps\.(.+)\.outputs\.([a-zA-Z][a-zA-Z0-9_]*)\Z")
_OUTPUT_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*\Z")
_JSON_FENCE_RE = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)
# A step `timeout` given as exactly one input reference — `"{{inputs.finder_timeout}}"`.
_TIMEOUT_REF_RE = re.compile(r"\A\{\{\s*inputs\.([a-zA-Z0-9_]+)\s*\}\}\Z")


class CodeStepError(Exception):
    """Raised by a ``run_code`` callback to fail a code step inline; ``str(exc)`` becomes
    the step's recorded output verbatim (e.g. ``"Error: …"``)."""


_NO_CODE_RUNNER = "Error: step {sid!r}: code steps need the execute_code plugin (enable it to run `kind: code` steps)"
_NO_TOOL_RUNNER = "Error: step {sid!r}: tool steps need the execute_code plugin (enable it to run `kind: tool` steps)"
# A `kind: tool` step (ADR 0136 D7) must not re-enter the workflow engine: a step that
# runs or edits workflows could recurse into its own run or rewrite the recipe mid-run.
WORKFLOW_TOOL_NAMES = frozenset({
    "run_workflow", "save_workflow", "get_workflow", "add_workflow_step", "update_workflow_step",
    "remove_workflow_step", "connect_workflow_steps", "disconnect_workflow_steps",
})


def _refs(text: str) -> list[str]:
    return _REF_RE.findall(text or "")


# Ceiling on a recipe-declared fan-out. High enough for any realistic panel, low
# enough that a typo (``max_concurrency: 500``) can't stampede the gateway.
MAX_FANOUT = 16

# What a step's output becomes when its opt-in ``timeout`` fires. Ends with an empty
# findings array so a review finder that degrades reads downstream as "no findings from
# this angle" rather than a parse error — the same shape protoPatch emits when it is
# unavailable. Dependents (synthesize/verify) proceed on the other steps' output.
_TIMEOUT_GAP = (
    "Gap: step {sid!r} exceeded its {timeout}s time budget and was cut off — no result "
    "from this step this run.\n\n```json\n[]\n```"
)
# Recognizes a persisted timeout Gap when a paused run is resumed: the seeded text is a
# degraded step's placeholder, not output to extract declared fields from.
_TIMEOUT_GAP_RE = re.compile(
    re.escape(_TIMEOUT_GAP).replace(re.escape("{sid!r}"), ".+?").replace(re.escape("{timeout}"), ".+?") + r"\Z",
    re.DOTALL,
)


def _bulk_priority_scope():
    """Run a fan-out step under the ADR 0115 D6 ``bulk`` model in-flight class (#3760), so a
    wide recipe fan-out queues behind interactive chat and ``default`` work on a saturated
    gateway lane instead of racing them. The class is carried in the limiter's ContextVar, so
    the step's subagent (and any task it spawns) inherits it.

    Best-effort by design (ADR 0115 Consequences — untagged work is ``default``): when the
    limiter module isn't importable (a host-free standalone test of just this engine, before
    any ``graph`` package is on the path) this degrades to a no-op context manager, exactly
    matching the limiter's own ``max_inflight: 0`` pass-through — the tagging never breaks a
    workflow run."""
    try:
        from graph.llm_limiter import BULK, priority_scope

        return priority_scope(BULK)
    except Exception:  # noqa: BLE001 — tagging is best-effort; a missing limiter must not fail a run
        import contextlib

        return contextlib.nullcontext()


def validate_recipe(recipe: dict, *, known_subagents: set[str] | None = None) -> list[str]:
    """Return a list of human-readable validation errors ([] = valid)."""
    errors: list[str] = []
    if not isinstance(recipe, dict):
        return ["recipe must be a mapping"]
    if not isinstance(recipe.get("name"), str) or not recipe["name"].strip():
        errors.append("missing 'name'")
    steps = recipe.get("steps")
    if not isinstance(steps, list) or not steps:
        return errors + ["'steps' must be a non-empty list"]
    width = recipe.get("max_concurrency")
    if width is not None and (not isinstance(width, int) or isinstance(width, bool) or not 1 <= width <= MAX_FANOUT):
        errors.append(f"'max_concurrency' must be an int in 1..{MAX_FANOUT}")

    input_names = {i.get("name") for i in (recipe.get("inputs") or []) if isinstance(i, dict)}
    ids: list[str] = []
    output_names: dict[str, set[str]] = {}
    for n, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(f"step #{n + 1} must be a mapping")
            continue
        sid = step.get("id")
        if not isinstance(sid, str) or not sid.strip():
            errors.append(f"step #{n + 1} missing 'id'")
        elif sid in ids:
            errors.append(f"duplicate step id {sid!r}")
        else:
            ids.append(sid)
        kind = step.get("kind", "subagent")
        if kind == "condition":
            if not isinstance(step.get("expr"), str) or not step["expr"].strip():
                errors.append(f"step {sid!r}: missing 'expr'")
        elif kind == "subagent":
            if not isinstance(step.get("subagent"), str) or not step["subagent"].strip():
                errors.append(f"step {sid!r}: missing 'subagent'")
            elif known_subagents is not None and step["subagent"] not in known_subagents:
                errors.append(f"step {sid!r}: unknown subagent {step['subagent']!r}")
            if not isinstance(step.get("prompt"), str) or not step["prompt"].strip():
                errors.append(f"step {sid!r}: missing 'prompt'")
        elif kind == "code":
            if not isinstance(step.get("code"), str) or not step["code"].strip():
                errors.append(f"step {sid!r}: missing 'code'")
            for key in ("subagent", "prompt"):
                if key in step:
                    errors.append(f"step {sid!r}: a code step takes no {key!r}")
            code_inputs = step.get("inputs")
            if code_inputs is not None and (
                not isinstance(code_inputs, dict)
                or not all(isinstance(k, str) and k and isinstance(v, str) for k, v in code_inputs.items())
            ):
                errors.append(f"step {sid!r}: 'inputs' must map names to template strings")
        elif kind == "tool":
            tool_name = step.get("tool")
            if not isinstance(tool_name, str) or not tool_name.strip():
                errors.append(f"step {sid!r}: missing 'tool'")
            elif tool_name.strip() in WORKFLOW_TOOL_NAMES:
                errors.append(f"step {sid!r}: tool {tool_name!r} is a workflow tool and can't run inside a workflow")
            for key in ("subagent", "prompt", "code"):
                if key in step:
                    errors.append(f"step {sid!r}: a tool step takes no {key!r}")
            tool_args = step.get("args")
            if tool_args is not None and (
                not isinstance(tool_args, dict)
                or not all(isinstance(k, str) and k and isinstance(v, str) for k, v in tool_args.items())
            ):
                errors.append(f"step {sid!r}: 'args' must map names to template strings")
        else:
            errors.append(f"step {sid!r}: unknown kind {kind!r}")
        names: set[str] = set()
        if "outputs" in step:
            specs = step["outputs"]
            if not isinstance(specs, list):
                errors.append(f"step {sid!r}: 'outputs' must be a list of mappings")
            else:
                for spec in specs:
                    if not isinstance(spec, dict):
                        errors.append(f"step {sid!r}: each output must be a mapping")
                        continue
                    name = spec.get("name")
                    if not isinstance(name, str) or not _OUTPUT_NAME_RE.fullmatch(name):
                        errors.append(f"step {sid!r}: invalid output name {name!r}")
                    elif name in names:
                        errors.append(f"step {sid!r}: duplicate output name {name!r}")
                    else:
                        names.add(name)
                    if spec.get("type") not in ("text", "json"):
                        errors.append(f"step {sid!r}: output {name!r} has unsupported type {spec.get('type')!r}")
        if isinstance(sid, str):
            output_names[sid] = names
        gate = step.get("gate")
        if gate is not None and gate != "human":
            errors.append(f"step {sid!r}: unsupported gate {gate!r} (only 'human' is supported)")
        timeout = step.get("timeout")
        timeout_ref = _TIMEOUT_REF_RE.match(timeout) if isinstance(timeout, str) else None
        if timeout_ref:
            # Resolved from the run's inputs (`_step_timeout`). Held to the same rule as a
            # prompt's references: a typo'd name must fail HERE, not when the step runs.
            if timeout_ref.group(1) not in input_names:
                errors.append(f"step {sid!r}: 'timeout' references unknown input 'inputs.{timeout_ref.group(1)}'")
        elif timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0
        ):
            errors.append(
                f"step {sid!r}: 'timeout' must be a positive number of seconds, or one '{{{{inputs.<name>}}}}' reference"
            )

    id_set = set(ids)
    condition_ids = {s.get("id") for s in steps if isinstance(s, dict) and s.get("kind") == "condition" and isinstance(s.get("id"), str)}
    # depends_on references + cycle check
    for step in steps:
        if not isinstance(step, dict):
            continue
        if "when" in step:
            when = step["when"]
            if not isinstance(when, dict) or not isinstance(when.get("step"), str) or type(when.get("is")) is not bool:
                errors.append(f"step {step.get('id')!r}: 'when' requires a step and boolean 'is'")
            else:
                if when["step"] not in condition_ids:
                    errors.append(f"step {step.get('id')!r}: when must reference a condition step")
                if when["step"] not in (step.get("depends_on") or []):
                    errors.append(f"step {step.get('id')!r}: when step must be in depends_on")
        for dep in step.get("depends_on", []) or []:
            if dep not in id_set:
                errors.append(f"step {step.get('id')!r}: depends_on unknown step {dep!r}")
    if not errors and _has_cycle(steps):
        errors.append("steps form a dependency cycle")

    # template references must resolve to a declared input or an existing step output
    code_input_templates = [
        v
        for s in steps
        if isinstance(s, dict)
        for kind, key in (("code", "inputs"), ("tool", "args"))
        if s.get("kind") == kind and isinstance(s.get(key), dict)
        for v in s[key].values()
        if isinstance(v, str)
    ]
    for text in [s.get(key, "") for s in steps if isinstance(s, dict) for key in ("prompt", "expr") if isinstance(s.get(key, ""), str)] + code_input_templates + [recipe.get("output", "")]:
        for ref in _refs(text):
            if ref.startswith("inputs."):
                if ref[len("inputs.") :] not in input_names:
                    errors.append(f"template references unknown input {ref!r}")
            elif step_ref := _step_ref(ref):
                sid, name = step_ref
                if name is not None and (sid not in id_set or name not in output_names.get(sid, set())):
                    errors.append(f"template references undeclared output {name!r} on step {sid!r}")
                elif name is None and sid not in id_set:
                    errors.append(f"template references unknown step {sid!r}")
            else:
                errors.append(f"unrecognized template reference {ref!r}")
    return errors


def _has_cycle(steps: list[dict]) -> bool:
    graph = {s["id"]: set(s.get("depends_on", []) or []) for s in steps if isinstance(s, dict) and s.get("id")}
    state: dict[str, int] = {}  # 0=visiting, 1=done

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return False
        if node in state:  # currently visiting → back-edge → cycle
            return True
        state[node] = 0
        for dep in graph.get(node, ()):  # dep must finish before node
            if dep in graph and visit(dep):
                return True
        state[node] = 1
        return False

    return any(visit(n) for n in graph)


def _render_value(value: Any, *, json_scalar: bool = False) -> str:
    """A structured input substitutes as JSON, not Python repr — a step prompt
    reading ``{{inputs.fields}}`` should see ``{"name": "Alice"}``, never
    ``{'name': 'Alice'}`` (which models copy verbatim into tool calls)."""
    if isinstance(value, (dict, list)) or (json_scalar and (value is None or isinstance(value, bool))):
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _step_ref(ref: str) -> tuple[str, str | None] | None:
    """``steps.<id>.outputs.<name>`` → ``(id, name)``; ``steps.<id>.output`` → ``(id, None)``;
    anything else → ``None``. The one parser validate/render/output_steps share."""
    if typed := _TYPED_REF_RE.fullmatch(ref):
        return typed.group(1), typed.group(2)
    if ref.startswith("steps.") and ref.endswith(".output"):
        return ref[len("steps.") : -len(".output")], None
    return None


def parse_step_outputs(step: dict, raw: str) -> dict:
    """Extract declared fields, raising a field-specific error for unusable output."""
    names = [spec["name"] for spec in step.get("outputs", [])]
    if not names:
        return {}
    fences = _JSON_FENCE_RE.findall(raw)
    try:
        value = json.loads(fences[-1] if fences else raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"outputs {', '.join(names)} require a JSON object") from exc
    if not isinstance(value, dict):
        raise ValueError(f"outputs {', '.join(names)} require a JSON object")
    missing = [name for name in names if name not in value]
    if missing:
        raise ValueError(f"missing declared outputs: {', '.join(missing)}")
    return {name: value[name] for name in names}


def render_template(text: str, inputs: dict, step_outputs: dict, structured: dict | None = None, *, expression: bool = False) -> str:
    def render(value: Any, *, json_scalar: bool = False) -> str:
        if expression:
            return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else repr(value)
        return _render_value(value, json_scalar=json_scalar)

    def sub(m: re.Match) -> str:
        ref = m.group(1)
        if ref.startswith("inputs."):
            return render(inputs.get(ref[len("inputs.") :], ""))
        if step_ref := _step_ref(ref):
            sid, name = step_ref
            fields = (structured or {}).get(sid, {}) if name is not None else {}
            if name in fields:
                return render(fields[name], json_scalar=True)
            return render(step_outputs.get(sid, ""))
        return m.group(0)

    return _REF_RE.sub(sub, text or "")


def _render_code_input(text: str, inputs: dict, step_outputs: dict, structured: dict) -> Any:
    """Keep a whole-reference input's native type; mixed templates remain text.

    Do not JSON-decode rendered strings: values such as ``"001"`` or ``"true"``
    must remain strings. Missing fields retain the prompt renderer's raw-output
    fallback, including inline failures from upstream steps.
    """
    if match := _REF_RE.fullmatch(text):
        ref = match.group(1)
        if ref.startswith("inputs."):
            return inputs.get(ref[len("inputs.") :], "")
        if step_ref := _step_ref(ref):
            sid, name = step_ref
            fields = structured.get(sid, {}) if name is not None else {}
            return fields[name] if name in fields else step_outputs.get(sid, "")
    return render_template(text, inputs, step_outputs, structured)


def render_tool_arg(text: str, inputs: dict, step_outputs: dict, structured: dict) -> Any:
    """A tool step's arg: a whole ``{{…}}`` reference to a dict/list/number/bool passes
    that value itself; anything else is the rendered template text."""
    value = _render_code_input(text, inputs, step_outputs, structured)
    if isinstance(value, (str, dict, list, int, float, bool)):
        return value
    return render_template(text, inputs, step_outputs, structured)


def _edited_tool_args(tool_name: str, edited: str) -> dict:
    """An edited resume's args for a tool step: a JSON object, optionally written as the
    gate card shows the call (``tool({...})``). The step's tool itself never changes."""
    text = edited.strip()
    if text.startswith(f"{tool_name}(") and text.endswith(")"):
        text = text[len(tool_name) + 1 : -1]
    args = json.loads(text)
    if not isinstance(args, dict):
        raise ValueError("edited tool args must be a JSON object")
    return args


_COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
            ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
            ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}


def evaluate_condition(expr: str) -> str:
    """Evaluate literal comparisons and boolean combinations without executing code."""
    tree = ast.parse(expr.strip(), mode="eval")
    allowed = (ast.Expression, ast.Constant, ast.Compare, ast.BoolOp, ast.UnaryOp,
               ast.Not, ast.And, ast.Or, ast.List, ast.Tuple, ast.Load, *_COMPARE)
    # Reject disallowed nodes even in short-circuited branches.
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise ValueError(f"disallowed node: {type(node).__name__}")

    def walk(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, (ast.List, ast.Tuple)):
            values = [walk(item) for item in node.elts]
            return tuple(values) if isinstance(node, ast.Tuple) else values
        if isinstance(node, ast.UnaryOp):
            return not walk(node.operand)
        if isinstance(node, ast.BoolOp):
            values = (bool(walk(value)) for value in node.values)
            return all(values) if isinstance(node.op, ast.And) else any(values)
        if isinstance(node, ast.Compare):
            left = walk(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = walk(comparator)
                if not _COMPARE[type(op)](left, right):
                    return False
                left = right
            return True
        raise ValueError(f"disallowed node: {type(node).__name__}")

    return "true" if walk(tree.body) else "false"


def _step_timeout(step: dict, inputs: dict) -> float | None:
    """A step's time budget in seconds, or None for unbounded.

    A literal number, or one ``{{inputs.<name>}}`` reference. The right budget depends on
    the model a deployment runs — a recipe constant calibrated on one lane silently
    truncates productive steps on a slower one — so a recipe can declare it as an input
    with a default and let the caller supply the operator's value.

    A reference that resolves to anything but a positive number RAISES: the alternative
    readings are "no timeout" (a hung step stalls the DAG, the thing `timeout` exists to
    prevent) or a guessed number. The step fails with the reason instead.
    """
    raw = step.get("timeout")
    if isinstance(raw, str):
        ref = _TIMEOUT_REF_RE.match(raw)
        name = ref.group(1) if ref else raw
        value = inputs.get(name) if ref else None
        try:
            seconds = float(value) if not isinstance(value, bool) else 0.0
        except (TypeError, ValueError):
            seconds = 0.0
        if not seconds > 0:  # also catches NaN
            raise ValueError(f"timeout input {name!r} resolved to {value!r}; it must be a positive number of seconds")
        return seconds
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def resolve_inputs(recipe: dict, provided: dict) -> tuple[dict, list[str]]:
    """Merge provided inputs with declared defaults; return (inputs, missing)."""
    resolved: dict[str, Any] = {}
    missing: list[str] = []
    provided = provided or {}
    for spec in recipe.get("inputs", []) or []:
        if not isinstance(spec, dict) or "name" not in spec:
            continue
        name = spec["name"]
        if name in provided and provided[name] not in (None, ""):
            resolved[name] = provided[name]
        elif "default" in spec:
            resolved[name] = spec["default"]
        elif spec.get("required"):
            missing.append(name)
    # pass through any extra provided inputs too
    for k, v in provided.items():
        resolved.setdefault(k, v)
    return resolved, missing


async def execute_workflow(
    recipe: dict,
    inputs: dict,
    *,
    run_step: Callable[..., Awaitable[str]],
    max_concurrency: int = 4,
    gate_check: Callable[[dict], str | None] | None = None,
    pause_fn: Callable[[str, dict], str | None] | None = None,
    seed_outputs: dict[str, str] | None = None,
    seed_skipped: list[str] | None = None,
    prompt_overrides: dict[str, str] | None = None,
    prefailed: dict[str, str] | None = None,
    skip_gate: set[str] | None = None,
    run_code: Callable[[str, dict, str], Awaitable[str]] | None = None,
    run_tool: Callable[[str, dict, str], Awaitable[str]] | None = None,
) -> dict:
    """Run the recipe's step DAG. ``run_step(subagent, prompt, step_id) -> output``.

    A step's optional ``profile`` is forwarded as a keyword to ``run_step``;
    steps without it retain the three-argument callback contract.

    Returns ``{"output": str, "steps": {id: output}, "failed": [ids],
    "outputs": {id: {name: value}}, "degraded": [ids], "skipped": [ids],
    "timings": {id: seconds}, "output_steps": [ids],
    "output_failed": bool}`` — ``output_failed`` is set when a step the output is
    rendered from failed, or every step did. Step failures are recorded inline
    (the step's output becomes the error text) so independent branches still complete —
    matching task_batch semantics.

    A step may carry an optional ``timeout`` (positive seconds). Exceeding it is
    graceful degradation, NOT a failure: the step yields an empty Gap result and its id
    is listed in ``degraded`` (not ``failed``), so dependents proceed on the other
    steps. Without it a hung subagent has no engine-level bound and stalls the DAG.
    ``timeout`` may also be one ``{{inputs.<name>}}`` reference (see ``_step_timeout``).

    A recipe's own ``max_concurrency`` wins over the caller's, so a declared fan-out is
    never serialized by a resource cap that knows nothing about this recipe's shape.

    ``gate_check(step_dict) -> "pause" | None`` (optional) is consulted for each
    ready step *before* it is dispatched. When it returns ``"pause"`` the run is
    parked: ``pause_fn(step_id, completed_outputs)`` persists the paused state and
    returns the run_id, and the engine returns ``{"paused": True, "paused_step":
    step_id, "run_id": run_id, "steps": {...done...}, "timings": {...}}`` instead of
    the normal envelope — the gated step's subagent is never spawned. Sequential gated steps
    pause one at a time (a downstream gated step isn't ready until its deps run).
    When ``gate_check`` is ``None`` the loop below is the exact pre-gate path.

    **Resume** (F3): a paused run is continued by re-invoking with the stored state.
    ``seed_outputs`` pre-loads already-completed steps (they are treated as done and
    never re-dispatched); ``seed_skipped`` retains skipped status for those outputs;
    ``skip_gate`` names step ids whose ``gate: human`` is
    bypassed (the operator already approved them); ``prompt_overrides`` substitutes a
    step's prompt verbatim (an *edited* resume); ``prefailed`` pre-records a step as
    failed with the given error text (a *rejected* resume) so its dependents inherit
    the error — exactly like an inline failure. These options default to empty, so a
    from-scratch run retains the pre-resume behavior.

    ``run_code(code, rendered_inputs, step_id) -> output`` (optional) runs a ``kind:
    code`` step; ``prompt_overrides`` replaces such a step's ``code``. Without it a code
    step fails inline with a message naming the execute_code plugin.

    ``run_tool(tool, rendered_args, step_id) -> output`` (optional) runs a ``kind: tool``
    step (ADR 0136 D7). Each ``args`` template is rendered; one that is exactly a single
    ``{{…}}`` reference passes the referenced value itself (an object stays an object).
    ``prompt_overrides`` replaces such a step's args with a JSON object (``tool({...})`` too). Without it a tool
    step fails inline with a message naming the execute_code plugin.
    """
    steps = recipe["steps"]
    # A recipe's declared fan-out width wins over the caller's default: the caller's cap
    # is a resource guard that knows nothing about this recipe's shape, and a parallel
    # stage wider than it gets silently serialized into waves (5 steps under a cap of 4
    # runs 4+1 and pays twice the slowest step for nothing).
    declared = recipe.get("max_concurrency")
    if isinstance(declared, int) and not isinstance(declared, bool) and 1 <= declared <= MAX_FANOUT:
        max_concurrency = declared
    by_id = {s["id"]: s for s in steps}
    pending = {s["id"]: set(s.get("depends_on", []) or []) for s in steps}
    done: dict[str, str] = dict(seed_outputs or {})
    structured: dict[str, dict] = {}
    failed: list[str] = []
    degraded: list[str] = []
    skipped = [sid for sid in (seed_skipped or []) if sid in done and sid in by_id]
    prompt_overrides = prompt_overrides or {}
    skip_gate = set(skip_gate or ())
    sem = asyncio.Semaphore(max(1, max_concurrency))

    # Resume-reject: pre-record the rejected step's error inline so its dependents see
    # it (like a normal inline failure). Seeded + rejected steps are already resolved —
    # drop them from the pending set so the DAG picks up from where it paused.
    for sid, err in (prefailed or {}).items():
        if sid in by_id:
            done[sid] = err
            if sid not in failed:
                failed.append(sid)
    for sid, raw in list(done.items()):
        if sid in by_id and by_id[sid].get("outputs") and sid not in failed and sid not in skipped:
            if _TIMEOUT_GAP_RE.match(str(raw)):
                # A step that timed out before the pause stays degraded on resume: there
                # are no fields to extract, and typed refs fall back to the Gap text
                # exactly as they did in the segment where it timed out.
                continue
            try:
                structured[sid] = parse_step_outputs(by_id[sid], raw)
            except ValueError as exc:
                done[sid] = f"Error: step {sid!r} raised ValueError: {exc}"
                failed.append(sid)
    for sid in list(pending):
        if sid in done:
            pending.pop(sid)

    timings: dict[str, float] = {}

    async def run_one(sid: str) -> tuple[str, str, bool]:
        step = by_id[sid]
        prompt = prompt_overrides[sid] if sid in prompt_overrides else render_template(step.get("prompt", ""), inputs, done, structured)
        timeout = None
        async with sem:
            started = time.monotonic()
            try:
                if step.get("kind") == "condition":
                    expr = render_template(step["expr"], inputs, done, structured, expression=True)
                    return sid, evaluate_condition(expr), False
                timeout = _step_timeout(step, inputs)
                if step.get("kind") == "code" and run_code is None:
                    return sid, _NO_CODE_RUNNER.format(sid=sid), True
                if step.get("kind") == "tool" and run_tool is None:
                    return sid, _NO_TOOL_RUNNER.format(sid=sid), True
                # ADR 0115 D6 (#3760): the step's subagent runs under `bulk`, scoped to just
                # this step execution — a fan-out is exactly the wide, non-urgent load the
                # limiter should queue behind interactive chat. `run_one` is its own task (via
                # gather), so this class is isolated to it and inherited by the subagent.
                with _bulk_priority_scope():
                    if step.get("kind") == "code":
                        code = prompt_overrides[sid] if sid in prompt_overrides else step["code"]
                        rendered = {
                            k: _render_code_input(v, inputs, done, structured) for k, v in (step.get("inputs") or {}).items()
                        }
                        call = run_code(code, rendered, sid)
                    elif step.get("kind") == "tool":
                        if sid in prompt_overrides:  # an edited resume: the operator's args, as JSON
                            args = _edited_tool_args(step["tool"].strip(), prompt_overrides[sid])
                        else:
                            args = {
                                k: render_tool_arg(v, inputs, done, structured) for k, v in (step.get("args") or {}).items()
                            }
                        call = run_tool(step["tool"].strip(), args, sid)
                    else:
                        profile_kwargs = {"profile": step["profile"]} if step.get("profile") else {}
                        call = run_step(step["subagent"], prompt, sid, **profile_kwargs)
                    if timeout is not None:
                        out = await asyncio.wait_for(call, timeout)
                    else:
                        out = await call
                raw = str(out)
                if step.get("outputs"):
                    structured[sid] = parse_step_outputs(step, raw)
                return sid, raw, False
            except (asyncio.TimeoutError, TimeoutError):
                # Graceful degradation, NOT a failure: an opt-in per-step `timeout` caps a
                # step that would otherwise run unbounded (with no engine-level timeout a
                # hung subagent stalls the whole DAG forever). The step yields an empty
                # result + a Gap — dependents proceed exactly as they do for protoPatch's
                # own Gap fallback — so a slow finder degrades the panel by one angle
                # instead of exhausting it into no verdict at all. Recorded as `degraded`
                # (distinct from `failed`) so the caller can see it happened.
                degraded.append(sid)
                return sid, _TIMEOUT_GAP.format(sid=sid, timeout=timeout), False
            except CodeStepError as exc:
                return sid, str(exc), True
            except Exception as exc:  # noqa: BLE001 — record inline, keep the DAG going
                return sid, f"Error: step {sid!r} raised {type(exc).__name__}: {exc}", True
            finally:
                # Time spent RUNNING, not queued behind the semaphore — otherwise a
                # serialized wave reads as a slow step and hides the width problem.
                timings[sid] = round(time.monotonic() - started, 2)

    while pending:
        ready = [sid for sid, deps in pending.items() if deps <= set(done)]
        if not ready:  # should be impossible post-validate (cycle) — guard anyway
            for sid in pending:
                done[sid] = f"Error: step {sid!r} skipped (unsatisfiable dependencies)"
                failed.append(sid)
            break
        for sid in list(ready):
            when = by_id[sid].get("when")
            reason = None
            if when and done[when["step"]] != str(when["is"]).lower():
                reason = f"condition {when['step']} was {done[when['step']]}"
            elif pending[sid] and pending[sid] <= set(skipped):
                reason = "all dependencies were skipped"
            if reason:
                done[sid] = f"Skipped: {reason}"
                skipped.append(sid)
                pending.pop(sid)
                ready.remove(sid)
        if gate_check is not None:
            gated = next(
                (sid for sid in ready if by_id[sid].get("kind") != "condition" and sid not in skip_gate and gate_check(by_id[sid]) == "pause"),
                None,
            )
            if gated is not None:  # park BEFORE spawning any subagent → no wasted work
                run_id = pause_fn(gated, done) if pause_fn is not None else None
                return {
                    "paused": True,
                    "paused_step": gated,
                    "run_id": run_id,
                    "steps": dict(done),
                    "outputs": dict(structured),
                    "failed": list(failed),
                    "skipped": list(skipped),
                    # Steps that ran before the gate are timed; omitting them here made
                    # the two completion paths disagree about the result shape, and a
                    # long step before a pause is exactly what you want to see.
                    "timings": dict(timings),
                    "degraded": list(degraded),
                }
        for sid, out, err in await asyncio.gather(*(run_one(s) for s in ready)):
            done[sid] = out
            if err:
                failed.append(sid)
        for sid in ready:
            pending.pop(sid)

    output_tpl = recipe.get("output") or f"{{{{steps.{steps[-1]['id']}.output}}}}"
    # The steps the final output is rendered from (#3940). The DAG deliberately keeps
    # going past a failed branch, so a run can fail a step and still deliver a valid
    # answer from a later one: the RUN failed only when the output itself carries a
    # failure, or nothing at all succeeded.
    output_steps = []
    for ref in _refs(output_tpl):
        if step_ref := _step_ref(ref):
            output_steps.append(step_ref[0])
    failed_set = set(failed)
    output_failed = any(sid in failed_set for sid in output_steps) or (
        bool(failed_set) and all(s["id"] in failed_set for s in steps)
    )
    return {
        "output": render_template(output_tpl, inputs, done, structured),
        "outputs": structured,
        "steps": done,
        "failed": failed,
        "skipped": skipped,
        "degraded": degraded,
        "timings": timings,
        "output_steps": output_steps,
        "output_failed": output_failed,
    }
