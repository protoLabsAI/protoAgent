"""Workflows plugin — declarative, multi-step subagent workflows (ADR 0002).

Extracted from core to an **opt-in plugin** (lean core): the engine/registry live here,
and the engine taps core **only via the plugin SDK** (`graph.sdk.run_subagent` +
`subagent_types`) — the first real consumer of the consumption SDK, never importing
`graph.agent` internals. `enabled: false` in the manifest → off by default.

Contributes:
  • tools  `run_workflow`, `save_workflow` (the agent runs/saves recipes), plus the
    graph-editing tools `get_workflow`, `add_workflow_step`, `update_workflow_step`,
    `remove_workflow_step`, `connect_workflow_steps`, `disconnect_workflow_steps`
    (ADR 0136 D5 — small validated edits instead of rewriting a whole recipe)
  • router `/api/plugins/workflows/{list, {name}/run, {name}/start, save, validate,
    runs, runs/all, runs/{id}, runs/{id}/resume, {name}}` (the console Studio surface)
  • recipe dir (its bundled recipes, also exposed to the shared registry per ADR 0027)
  • run state — every execution persists a durable per-run audit record (`run_state.py`)

Two run shapes serve two callers. The agent tool and the legacy `POST /{name}/run`
are **synchronous** — the caller wants the final output in the reply. The Studio
uses `POST /{name}/start`: inputs are validated up front (a bad request 400s, it
never mints a failed run), the DAG executes detached, and the console polls
`GET /runs/{run_id}` — whose record now carries the step graph + per-step lifecycle
(`step_started`/`step_done`) — to render a live timeline.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path
from typing import Annotated, Any, Awaitable, Callable

import yaml
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from graph import sdk
from plugins.workflows.engine import (
    CodeStepError,
    render_tool_arg,
    execute_workflow,
    parse_step_outputs,
    render_template,
    resolve_inputs,
    validate_recipe,
)
from plugins.workflows.registry import WorkflowRegistry
from plugins.workflows.step_library import NAME_RE as LIBRARY_NAME_RE
from plugins.workflows.step_library import StepLibrary
from plugins.workflows.step_library import validate_step as validate_library_step
from plugins.workflows.run_state import (
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_PAUSED,
    WorkflowRunStore,
)

log = logging.getLogger("protoagent.plugins.workflows")


def _note_unrecorded_writer(state: Any) -> None:
    """Code and subagent steps can change project files outside the per-turn undo
    journal. Lazy host import; never fails the run."""
    try:
        from tools.turn_undo import note_unrecorded

        note_unrecorded(state, "run_workflow")
    except Exception:  # noqa: BLE001 — a host without the journal must still run workflows
        log.warning("[workflows] could not note run for undo", exc_info=True)


_RECIPES = Path(__file__).parent / "recipes"

_PAUSE_PREVIEW = 400  # chars of each prior step's output shown in the pause notice

# Terminal-run retention (`.runs/` pruning); `workflow_runs.max_runs` (the plugin's own config
# section — `workflows:` is core's) overrides in register().
_MAX_RUNS = 200

# Detached Studio runs — referenced so the loop can't GC an in-flight DAG.
_BG_TASKS: set[asyncio.Task] = set()


def _spawn(coro: Awaitable) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


def _paused_message(name: str, result: dict) -> str:
    """Operator-facing pause status block — the ``run_workflow`` tool return and the
    chat ``/<recipe>`` reply (the console reads the structured ``paused``/``run_id``
    fields instead). Self-sufficient by design: recipe, parked step, run id, the
    prior steps' outputs (the operator's decision context), and both resume paths —
    everything needed to act without opening the panel."""
    run_id = result.get("run_id")
    lines = [
        f"⏸️ Workflow {name!r} paused — step {result['paused_step']!r} needs operator approval.",
        "",
        f"- Recipe: {name}",
        f"- Paused step: {result['paused_step']}",
        f"- Run id: {run_id}",
    ]
    prior = result.get("steps") or {}
    if prior:
        lines += ["", "Completed steps so far:"]
        for sid, out in prior.items():
            preview = " ".join(str(out).split())
            if len(preview) > _PAUSE_PREVIEW:
                preview = preview[:_PAUSE_PREVIEW] + "…"
            lines.append(f"- {sid}: {preview}")
    lines += [
        "",
        "Resume from the console's Workflows → Pending Gates panel, or via "
        f"POST /api/plugins/workflows/runs/{run_id}/resume (action: approve | edit | reject).",
    ]
    return "\n".join(lines)


def _writable_dir() -> Path:
    """The writable workflow dir — saved recipes AND run state (``.runs/``) live here.
    ``workflow_dir`` config is used verbatim when an operator overrides it; the legacy
    ``/sandbox`` default maps to the per-instance ``instance_root/workflows`` store."""
    from infra.paths import instance_paths

    cfg = sdk.config()
    configured = getattr(cfg, "workflow_dir", "") or ""
    if configured and not str(configured).startswith("/sandbox"):
        writable = Path(configured).expanduser()
    else:
        writable = instance_paths().store("workflows")
    writable.mkdir(parents=True, exist_ok=True)
    return writable


def _build_registry(extra_dirs: list[str] | None) -> WorkflowRegistry:
    """Bundled recipes + other enabled plugins' recipe dirs (ADR 0027) + a writable dir
    (user/agent-saved recipes win on a name clash)."""
    dirs: list[str] = [str(_RECIPES)]
    for d in extra_dirs or []:
        if Path(d).is_dir():
            dirs.append(str(d))
    writable = _writable_dir()
    dirs.append(str(writable))
    return WorkflowRegistry(dirs, writable_dir=str(writable))


def _prepare(reg: WorkflowRegistry, name: str, inputs: dict) -> tuple[dict, dict]:
    """Validate the recipe + resolve inputs — everything that should fail the CALLER
    (a 400 / readable tool error), long before a run record exists. Raises ValueError."""
    recipe = reg.get(name)
    if recipe is None:
        raise ValueError(f"no workflow named {name!r}")
    errs = validate_recipe(recipe, known_subagents=sdk.subagent_types())
    if errs:
        raise ValueError("invalid workflow: " + "; ".join(errs))
    resolved, missing = resolve_inputs(recipe, inputs or {})
    if missing:
        raise ValueError(f"missing required input(s): {', '.join(missing)}")
    return recipe, resolved


async def _run_prepared(
    recipe: dict,
    name: str,
    resolved: dict,
    run_store: WorkflowRunStore,
    run_id: str,
    on_step=None,
    seed_outputs: dict[str, str] | None = None,
    seed_run_id: str | None = None,
) -> dict:
    """Execute an already-validated recipe against its live run record: the store is
    updated at each step dispatch/completion (the Studio's polling target) and closed
    out with the final envelope on finish/pause.

    ``seed_outputs`` (#3571) hands in outputs for steps already run elsewhere — they
    are recorded as seeded and never dispatched, so a caller holding a finished run's
    ``steps`` can re-run one late step (a flaky verifier) without repaying the rest.
    ``seed_run_id`` optionally identifies that source run for review-context references;
    missing records or mismatched outputs leave the provenance unknown."""
    run_store.seed(seed_outputs or {}, source_run_id=seed_run_id)
    run_store.begin_receipts(recipe["steps"])

    async def _run_step(subagent_type: str, prompt: str, step_id: str, *, profile: str | None = None) -> str:
        run_store.step_started(step_id, prompt=prompt)
        if on_step:
            await _safe(on_step, {"phase": "start", "step_id": step_id, "subagent": subagent_type})
        out = await _captured_step(run_store, name, subagent_type, prompt, step_id, run_id, profile=profile)
        _check_declared_outputs(recipe, step_id, out)
        run_store.step_done(step_id, out)
        if on_step:
            await _safe(on_step, {"phase": "end", "step_id": step_id, "subagent": subagent_type, "output": out})
        return out

    def _gate_check(step: dict) -> str | None:
        # `gate: human` parks the run for operator approval before the step is dispatched.
        # validate_recipe guarantees `human` is the only accepted value, so anything else
        # (absent gate included) runs normally.
        return "pause" if step.get("gate") == "human" else None

    def _pause(step_id: str, completed: dict) -> str | None:
        return run_store.pause(step_id, completed)

    try:
        # The run is an edge in the delegation ledger (#4726), keyed by its run_id, so its
        # steps nest under it and the run file joins the ledger on `task_id = run_id`.
        # Inside a turn it hangs off the turn's run; from Studio or REST it is a root.
        with sdk.delegation(
            to_kind="workflow", to_name=name, what=f"workflow {name}", origin="workflow", task_id=run_id
        ) as edge:
            # One trace per run: every step's `subagent:` span nests under it, instead of each
            # becoming its own root trace when the run has no turn around it (Studio, REST).
            async with sdk.trace_run(
                f"workflow:{name}", run_id=run_id, input=resolved, metadata={"workflow": name}
            ) as traced:
                result = await execute_workflow(
                    recipe,
                    resolved,
                    run_step=_run_step,
                    # Caller default only — a recipe declaring its own fan-out width wins inside
                    # the engine (a 5-step parallel stage must not be serialized by a cap of 4).
                    max_concurrency=getattr(sdk.config(), "subagent_max_concurrency", 3),
                    gate_check=_gate_check,
                    pause_fn=_pause,
                    seed_outputs=seed_outputs,
                    run_code=_code_runner(recipe, run_store, run_id, on_step),
                    run_tool=_tool_runner(recipe, run_store, run_id, on_step),
                )
                _trace_outcome(traced, result)
            if result.get("failed"):  # the engine returns failed steps; it doesn't raise
                edge.outcome = "failed"
                edge.error = "failed steps: " + ", ".join(str(x) for x in result["failed"])
    except asyncio.CancelledError:
        _finish_stopped(run_store)
        raise
    except BaseException:  # or its record is left "running" forever
        run_store.finish(STATUS_FAILED)
        raise
    result.update(run_store.receipt_fields())
    if result.get("paused"):  # parked at a `gate: human` step — durable + resumable, not terminal
        run_store.record_engine_steps(result)
        result.setdefault("run_id", run_id)
        result["output"] = _paused_message(name, result)
        return result
    # Failed steps never reach _run_step's step_done (the engine records their error
    # text inline) — mirror that error text into the run record.
    for sid in result["failed"]:
        run_store.step_done(sid, result["steps"][sid], failed=True)
    run_store.finish(STATUS_FAILED if result["failed"] else STATUS_DONE, result)
    result["run_id"] = run_id
    return result


async def _execute(
    reg: WorkflowRegistry,
    name: str,
    inputs: dict,
    on_step=None,
    run_store=None,
    seed_outputs: dict[str, str] | None = None,
    seed_run_id: str | None = None,
) -> dict:
    """Validate → resolve → run a recipe over subagents (each step via the SDK). Raises
    ValueError on unknown/invalid recipe or missing inputs.

    Every execution gets a UUID run_id and a durable audit trail: a ``WorkflowRunStore``
    (default: ``{writable_dir}/.runs/{run_id}.json``) is written on start, at each step
    dispatch and completion, and on finish."""
    recipe, resolved = _prepare(reg, name, inputs)
    if run_store is None:
        run_store = WorkflowRunStore(_writable_dir() / ".runs")
    run_id = run_store.start(name, resolved, steps=recipe.get("steps"))
    run_store.prune(keep=_MAX_RUNS)
    return await _run_prepared(
        recipe, name, resolved, run_store, run_id, on_step,
        seed_outputs=seed_outputs, seed_run_id=seed_run_id,
    )


async def _start_background(
    reg: WorkflowRegistry,
    name: str,
    inputs: dict,
    notify: Callable[[str, dict], None] | None = None,
    run_store: WorkflowRunStore | None = None,
    *,
    seed_outputs: dict[str, str] | None = None,
    seed_run_id: str | None = None,
) -> str:
    """The Studio's run shape: validate NOW (a bad request fails the caller, it never
    mints a failed run record), create the run record, execute detached, return the
    run_id the console polls. ``notify(event, data)`` fires on the terminal/paused
    transition (the plugin event bus — a rail dot when the operator looks away)."""
    recipe, resolved = _prepare(reg, name, inputs)
    if run_store is None:
        run_store = WorkflowRunStore(_writable_dir() / ".runs")
    run_id = run_store.start(name, resolved, steps=recipe.get("steps"))
    run_store.prune(keep=_MAX_RUNS)

    async def _run() -> None:
        try:
            result = await _run_prepared(
                recipe, name, resolved, run_store, run_id,
                seed_outputs=seed_outputs, seed_run_id=seed_run_id,
            )
        except Exception:  # noqa: BLE001 — the record is already finished(FAILED)
            log.exception("[workflows] background run %s (%s) failed", run_id, name)
            if notify:
                notify("run-finished", {"run_id": run_id, "recipe": name, "status": STATUS_FAILED})
            return
        if notify:
            if result.get("paused"):
                notify("run-paused", {"run_id": run_id, "recipe": name, "paused_step": result.get("paused_step")})
            else:
                status = STATUS_FAILED if result.get("failed") else STATUS_DONE
                notify("run-finished", {"run_id": run_id, "recipe": name, "status": status})

    _spawn(_run())
    return run_id


def _finish_stopped(run_store: WorkflowRunStore) -> None:
    """Close out a run whose task was cancelled. A cancel is its own terminal state
    (#3957) — stopped, not broken — EXCEPT when the stall guard sent it (#3940): that
    turn failed ("The turn stalled …"), so the run did too, and says why."""
    stalled = sdk.turn_stop_reason()
    if stalled:
        run_store.finish(STATUS_FAILED, error=stalled)
    else:
        run_store.finish(STATUS_CANCELLED)


async def _captured_step(
    run_store: WorkflowRunStore,
    name: str,
    subagent_type: str,
    prompt: str,
    step_id: str,
    run_id: str,
    *,
    profile: str | None = None,
) -> str:
    # Scope belongs to the engine's step task, including wait_for's timeout task.
    capture = None
    try:
        with sdk.capture_tool_receipts() as capture:
            run_store.step_review_context(step_id, {"status": "unknown"})
            capture.review_context_callback = lambda context: run_store.step_review_context(step_id, context)
            run_store.step_receipts(step_id, capture.snapshot())
            return await _traced_step(
                name, subagent_type, prompt, step_id, run_id, **({"profile": profile} if profile else {})
            )
    finally:
        # Exit first: interruption and unfinished calls must be accounted for.
        if capture is not None:
            run_store.step_receipts(step_id, capture.snapshot())


async def _traced_step(
    name: str, subagent_type: str, prompt: str, step_id: str, run_id: str, *, profile: str | None = None
) -> str:
    """One step's subagent, with the step's identity on its ``subagent:`` span (#3565).

    The run's own keys (``run_id``, ``workflow``, ``parent_session_id``, the redacted
    ``input_*`` values) arrive from the enclosing ``sdk.trace_run``; this adds which step
    it was, so a trace answers "which lane of which run" without a timestamp join."""
    description = f"workflow {name}:{step_id}"
    with sdk.trace_attributes(
        {"workflow": name, "step_id": step_id, "subagent": subagent_type}, tags=[f"step:{step_id}"]
    ):
        # A step prompt is the recipe's template with earlier steps' output (finder reports,
        # a PR diff, comments) interpolated in. A tool name inside that data is not a request
        # for the tool, and the dispatch-time scan refused the step on it (#4501).
        #
        # Supply a ledger-only fallback for standalone steps (#4612). The SDK preserves
        # an enclosing chat's session and keeps this synthetic identity out of tool state.
        # The run_id is the same key the workflow edge and trace use (`task_id = run_id`).
        out = await sdk.run_subagent(
            subagent_type, prompt, description=description, check_prompt_tools=False, session_id=f"workflow:{run_id}",
            **({"profile": profile} if profile else {}),
        )
    return _strip_completed_header(out, subagent_type, description)


def _strip_completed_header(out: str, subagent_type: str, description: str) -> str:
    """Drop the ``[<subagent> completed: <description>]`` line ``run_subagent`` puts on a
    CLEAN finish (#3946). It's a tool-result marker for a lead model reading ``task()``
    output; in a workflow the step output is the deliverable — threaded into later prompts
    and, for the last step, returned as the reply — so it surfaced as a raw
    ``[researcher completed: workflow …]`` first line. Nothing parses it. The warning
    headers (hard-stopped / ended without its deliverable) are KEPT: they tell a
    downstream synthesize step, and the operator, to treat the lane as a Gap."""
    header = f"[{subagent_type} completed: {description}]"
    if not isinstance(out, str) or not out.startswith(header):
        return out
    rest = out[len(header) :]
    if rest.startswith("\n\n"):
        return rest[2:]
    if rest.strip() == "-- no output produced.":
        return "(no output produced)"
    return out


def _code_runner(
    recipe: dict, run_store: WorkflowRunStore, run_id: str, on_step=None
) -> Callable[[str, dict, str], Awaitable[str]]:
    """The engine's ``run_code`` for ``kind: code`` steps (ADR 0136 D3): runs the script
    through another plugin's ``execute_code.run`` service, resolved at CALL time (ADR 0116)
    so enabling/disabling execute_code takes effect without reloading this plugin. The step
    is recorded like a subagent step, with its code in the record's ``prompt`` field."""

    async def _run_code(code: str, inputs: dict, step_id: str) -> str:
        run_store.step_started(step_id, prompt=code)
        if on_step:
            await _safe(on_step, {"phase": "start", "step_id": step_id, "subagent": "code"})
        lookup = getattr(sdk, "service", None)
        run = lookup("execute_code.run") if lookup is not None else None
        if run is None:
            raise CodeStepError(
                f"Error: step {step_id!r}: code steps need the execute_code plugin — enable a version "
                "of execute_code that provides the `execute_code.run` service"
            )
        reply = await run(code, inputs=inputs, session_id=f"workflow:{run_id}")
        reply = reply if isinstance(reply, dict) else {"ok": False, "error": f"unexpected reply {reply!r}"}
        if not reply.get("ok"):
            raise CodeStepError(f"Error: step {step_id!r} code failed: {reply.get('error') or 'unknown error'}")
        result = reply.get("result")
        out = json.dumps(result, ensure_ascii=False) if result is not None else str(reply.get("stdout") or "")
        _check_declared_outputs(recipe, step_id, out)
        run_store.step_done(step_id, out)
        if on_step:
            await _safe(on_step, {"phase": "end", "step_id": step_id, "subagent": "code", "output": out})
        return out

    return _run_code


def _tool_call_label(tool_name: str, args: dict) -> str:
    """How a tool step reads in its run record and gate card: ``tool(<json args>)``."""
    return f"{tool_name}({json.dumps(args, ensure_ascii=False, default=str)})"


def _tool_runner(
    recipe: dict, run_store: WorkflowRunStore, run_id: str, on_step=None
) -> Callable[[str, dict, str], Awaitable[str]]:
    """The engine's ``run_tool`` for ``kind: tool`` steps (ADR 0136 D7): calls ONE agent
    tool through the execute_code plugin's ``execute_code.call_tool`` service — so the call
    goes through the bridge allowlist, enforcement gate and ``ptc:`` audit row — resolved
    at CALL time (ADR 0116). The step is recorded like a subagent step, with
    ``tool(<json args>)`` in the record's ``prompt`` field."""

    async def _run_tool(tool_name: str, args: dict, step_id: str) -> str:
        run_store.step_started(step_id, prompt=_tool_call_label(tool_name, args))
        if on_step:
            await _safe(on_step, {"phase": "start", "step_id": step_id, "subagent": "tool"})
        lookup = getattr(sdk, "service", None)
        call = lookup("execute_code.call_tool") if lookup is not None else None
        if call is None:
            raise CodeStepError(
                f"Error: step {step_id!r}: tool steps need the execute_code plugin — enable a version "
                "of execute_code that provides the `execute_code.call_tool` service"
            )
        reply = await call(tool_name, args, session_id=f"workflow:{run_id}")
        reply = reply if isinstance(reply, dict) else {"ok": False, "error": f"unexpected reply {reply!r}"}
        if not reply.get("ok"):
            raise CodeStepError(
                f"Error: step {step_id!r} tool {tool_name} failed: {reply.get('error') or 'unknown error'}"
            )
        output = reply.get("output")
        if isinstance(output, (dict, list)):
            out = json.dumps(output, ensure_ascii=False, default=str)
        else:
            out = "" if output is None else str(output)
        _check_declared_outputs(recipe, step_id, out)
        run_store.step_done(step_id, out)
        if on_step:
            await _safe(on_step, {"phase": "end", "step_id": step_id, "subagent": "tool", "output": out})
        return out

    return _run_tool


def _trace_outcome(traced: sdk.TracedRun, result: dict) -> None:
    # A paused run's operator message is composed after the run returns; the trace
    # just says where it parked.
    paused = result.get("paused_step") if result.get("paused") else None
    traced.output(
        f"paused at gated step {paused!r}" if paused else result.get("output", ""),
        failed=bool(result.get("failed")),
        metadata={"failed_steps": list(result.get("failed") or []), "paused_step": result.get("paused_step")},
    )


async def _safe(cb: Callable[[dict], Awaitable[None]], event: dict) -> None:
    try:
        await cb(event)
    except Exception:  # noqa: BLE001 — progress is best-effort, never fatal
        pass


def _check_declared_outputs(recipe: dict, step_id: str, out: str) -> None:
    """Extract a step's declared ``outputs`` before its completion is recorded or
    announced: a ``ValueError`` here propagates to the engine, which records the step
    as an inline failure — so ``step_done``/``on_step("end")`` never signal success
    for a step the engine then fails on unusable output."""
    step = next((s for s in recipe.get("steps", []) if s.get("id") == step_id), None)
    if step is not None and step.get("outputs"):
        parse_step_outputs(step, str(out))


def _rendered_gate_prompt(recipe: dict, state: dict) -> str:
    """The paused step's prompt, templated with the run's inputs + prior outputs — what
    the operator actually approves (never raw ``{{...}}`` syntax)."""
    pending = state.get("pending_step")
    step = next((s for s in recipe.get("steps", []) if s.get("id") == pending), None) if recipe else None
    if step is None:
        return ""
    done = state.get("step_outputs") or {}
    structured = {}
    for prior in recipe.get("steps", []):
        if prior["id"] in done and prior.get("outputs"):
            try:
                structured[prior["id"]] = parse_step_outputs(prior, done[prior["id"]])
            except ValueError:
                pass  # Inline failures remain visible through the raw output fallback.
    if step.get("kind") == "code":  # nothing is templated into a code step's script
        return step.get("code", "")
    if step.get("kind") == "tool":  # what the operator approves: the call with its rendered args
        args = {
            k: render_tool_arg(v, state.get("inputs") or {}, done, structured)
            for k, v in (step.get("args") or {}).items()
        }
        return _tool_call_label(str(step.get("tool", "")), args)
    return render_template(step.get("prompt", ""), state.get("inputs") or {}, done, structured)


def _paused_run_view(reg: WorkflowRegistry, state: dict) -> dict:
    """One paused run as the console's Pending Gates card consumes it: identity, the
    step it's parked on, that step's RENDERED prompt, the prior outputs, timestamps."""
    return {
        "run_id": state.get("run_id"),
        "recipe_name": state.get("recipe_name"),
        "paused_step": state.get("pending_step"),
        "prompt": _rendered_gate_prompt(reg.get(state.get("recipe_name")), state),
        "step_outputs": state.get("step_outputs") or {},
        "inputs": state.get("inputs") or {},
        "created_at": state.get("created_at"),
        "updated_at": state.get("updated_at"),
    }


def _list_paused_runs(reg: WorkflowRegistry, run_store: WorkflowRunStore | None = None) -> list[dict]:
    """Every paused run (the Pending Gates queue), rendered for the console. Empty when
    none are parked."""
    if run_store is None:
        run_store = WorkflowRunStore(_writable_dir() / ".runs")
    return [_paused_run_view(reg, state) for state in run_store.paused()]


def _resume_precheck(run_store: WorkflowRunStore, run_id: str, action: str, edits: dict | None) -> dict:
    """The resume guards that must fail the CALLER — before anything flips on disk.
    Failing later would orphan the run: gone from the pending list, stuck ``running``,
    unresumable (QA panel blocker). Returns the paused state. Raises ValueError."""
    if action not in ("approve", "edit", "reject"):
        raise ValueError(f"unknown resume action {action!r} (approve | edit | reject)")
    # A non-empty STRING is required. `str(x).strip()` was the old check, but
    # `str(None)` == "None" (truthy), so a JSON `null` prompt slipped past this up-front
    # guard, flipped the run to `running`, then failed a second check too late —
    # orphaning it (#2143). isinstance catches null / missing / non-string here.
    _edit_prompt = (edits or {}).get("prompt")
    if action == "edit" and not (isinstance(_edit_prompt, str) and _edit_prompt.strip()):
        raise ValueError("edit action requires a non-empty edits.prompt")
    state = run_store.load(run_id)
    if state is None:
        raise ValueError(f"no run {run_id!r}")
    if state.get("status") != STATUS_PAUSED:
        raise ValueError(f"run {run_id!r} is not paused (status: {state.get('status')})")
    if not state.get("pending_step"):
        raise ValueError(f"run {run_id!r} has no pending step to resume")
    return state


async def _resume(
    reg: WorkflowRegistry,
    run_id: str,
    action: str,
    edits: dict | None = None,
    run_store: WorkflowRunStore | None = None,
) -> dict:
    """Continue a paused run from its parked step. ``action``:

    * ``approve`` — run the gated step with its original (templated) prompt.
    * ``edit``    — run the gated step with ``edits["prompt"]`` verbatim; downstream
      steps see the edited step's output.
    * ``reject``  — mark the gated step failed (``rejected by operator``); the DAG
      continues and dependents inherit the error (inline-failure semantics).

    The stored state (recipe, inputs, completed outputs) is re-fed to
    ``execute_workflow`` with the done steps seeded, so nothing already-run re-runs.
    The run flips to ``running`` and then to ``done``/``failed`` (or re-``paused`` if a
    *downstream* gate is hit). Raises ``ValueError`` on an unknown/non-paused run."""
    if run_store is None:
        run_store = WorkflowRunStore(_writable_dir() / ".runs")
    state = _resume_precheck(run_store, run_id, action, edits)
    pending_step = state["pending_step"]

    name = state["recipe_name"]
    recipe = reg.get(name)
    if recipe is None:
        raise ValueError(f"no workflow named {name!r}")
    inputs = dict(state.get("inputs") or {})
    completed = dict(state.get("step_outputs") or {})

    # Re-attach the store to this run and flip it back to `running` before dispatching.
    run_store.resume(run_id)
    run_store.begin_receipts(recipe["steps"])

    async def _run_step(subagent_type: str, prompt: str, step_id: str, *, profile: str | None = None) -> str:
        run_store.step_started(step_id, prompt=prompt)
        out = await _captured_step(run_store, name, subagent_type, prompt, step_id, run_id, profile=profile)
        _check_declared_outputs(recipe, step_id, out)
        run_store.step_done(step_id, out)
        return out

    def _gate_check(step: dict) -> str | None:
        return "pause" if step.get("gate") == "human" else None

    kwargs: dict[str, Any] = {
        "run_step": _run_step,
        "max_concurrency": getattr(sdk.config(), "subagent_max_concurrency", 3),
        "gate_check": _gate_check,
        "pause_fn": lambda step_id, done: run_store.pause(step_id, done),
        "seed_outputs": completed,
        "seed_skipped": state.get("skipped", []),
        "skip_gate": {pending_step},  # the operator already decided this gate's fate
        "run_code": _code_runner(recipe, run_store, run_id),
        "run_tool": _tool_runner(recipe, run_store, run_id),
    }
    if action == "reject":
        kwargs["prefailed"] = {pending_step: "rejected by operator"}
    elif action == "edit":
        edited = (edits or {}).get("prompt")
        if edited is None:
            raise ValueError("edit resume requires edits.prompt")
        kwargs["prompt_overrides"] = {pending_step: edited}

    try:
        async with sdk.trace_run(
            f"workflow:{name}",
            run_id=run_id,
            input={"resume": action, "step": pending_step},
            inputs=inputs,  # the run's own parameters, so a resumed segment joins like the first
            metadata={"workflow": name, "resume_action": action, "resumed_step": pending_step},
        ) as traced:
            result = await execute_workflow(recipe, inputs, **kwargs)
            _trace_outcome(traced, result)
    except asyncio.CancelledError:
        _finish_stopped(run_store)
        raise
    except BaseException:  # or its record is left "running" forever
        run_store.finish(STATUS_FAILED)
        raise
    result.update(run_store.receipt_fields())
    if result.get("paused"):  # a DOWNSTREAM gate — durable + resumable again, not terminal
        run_store.record_engine_steps(result)
        result.setdefault("run_id", run_id)
        result["output"] = _paused_message(name, result)
        return result
    # Failed steps (inline errors + a reject) never hit _run_step's step_done — mirror
    # their error text into the record, matching _run_prepared's finish path.
    for sid in result["failed"]:
        run_store.step_done(sid, result["steps"][sid], failed=True)
    run_store.finish(STATUS_FAILED if result["failed"] else STATUS_DONE, result)
    result["run_id"] = run_id
    return result


def register(registry: Any) -> None:
    # Other plugins' recipe dirs are NOT knowable here: every plugin gets its own
    # PluginRegistry, and this in-tree plugin registers before the instance-installed
    # ones, so the accumulated dir list (STATE.plugin_workflow_dirs) is only complete
    # AFTER the full load — an eager scan would permanently miss every git-installed
    # plugin's workflows/ dir (the ADR 0027 bundle promise). Resolve lazily instead:
    # every access goes through _reg(), which rebuilds the WorkflowRegistry whenever
    # the plugin-dir set changed (first use after boot, hot install, config reload).
    # Rescanning a handful of YAML files is cheap; staleness here is silent data loss.
    from runtime.state import STATE

    global _MAX_RUNS
    cfg = getattr(registry, "config", None) or {}
    try:
        _MAX_RUNS = max(1, int(cfg.get("max_runs", _MAX_RUNS)))
    except (TypeError, ValueError):
        pass

    _cache: dict[str, Any] = {"dirs": None, "reg": None}

    def _reg() -> WorkflowRegistry:
        dirs = tuple(str(d) for d in (getattr(STATE, "plugin_workflow_dirs", None) or ()))
        if _cache["reg"] is None or dirs != _cache["dirs"]:
            _cache["dirs"] = dirs
            _cache["reg"] = _build_registry(list(dirs))
        return _cache["reg"]

    def _notify(event: str, data: dict) -> None:
        # Bus broadcast (ADR 0039) — best-effort; a Studio that's open polls anyway.
        try:
            registry.emit(event, data)
        except Exception:  # noqa: BLE001
            pass

    class _LiveRegistry:
        """What STATE.workflow_registry publishes — a thin proxy so consumers that
        grabbed it once (chat slash-command, console) always see the current scan."""

        def __getattr__(self, name: str) -> Any:
            return getattr(_reg(), name)

    # Publish the registry + a runner onto runtime state so core surfaces that predate
    # the plugin (the chat `/<recipe>` slash-command) can use workflows WITHOUT importing
    # this plugin — both are None when the plugin is disabled, which gates those paths.
    async def _run(
        name: str, inputs: dict | None = None, on_step=None, *, seed_outputs: dict[str, str] | None = None,
        seed_run_id: str | None = None,
    ) -> dict:
        # `seed_outputs` (#3571): outputs for steps already run — the engine treats them
        # as done, so only the steps downstream of the missing ones are dispatched.
        return await _execute(
            _reg(), name, inputs or {}, on_step, seed_outputs=seed_outputs,
            **({"seed_run_id": seed_run_id} if seed_run_id is not None else {}),
        )

    STATE.workflow_registry = _LiveRegistry()
    STATE.workflow_run = _run

    @tool
    async def run_workflow(
        name: str = "", inputs: dict | None = None, state: Annotated[Any, InjectedState] = None,
    ) -> str:
        """Run a saved multi-step workflow recipe over subagents.

        Workflows chain subagent steps (some in parallel), threading each step's output
        into the next — for repeatable jobs like research→synthesize→write. Pass an empty
        ``name`` to list the available workflows and their inputs.

        Args:
            name: The workflow name (empty lists them).
            inputs: Mapping of the workflow's declared inputs to values.
        """
        if not name.strip():
            summaries = _reg().list()
            if not summaries:
                return "No workflows are available."
            lines = ["Available workflows:"]
            for s in summaries:
                req = [i["name"] for i in s["inputs"] if i["required"]]
                lines.append(f"- {s['name']}: {s['description']} (inputs: {', '.join(req) or 'none required'})")
            return "\n".join(lines)
        _note_unrecorded_writer(state)
        try:
            result = await _execute(_reg(), name, inputs or {})
        except ValueError as exc:
            return f"Workflow {name!r}: {exc}"
        if result.get(
            "paused"
        ):  # gated step reached — the full status block (recipe, step, run id, prior outputs, resume paths)
            return _paused_message(name, result)
        return result["output"]

    @tool
    async def save_workflow(
        name: str,
        description: str,
        steps: list[dict],
        inputs: list[dict] | None = None,
        output: str = "",
    ) -> str:
        """Save a reusable multi-step workflow so it can be re-run with run_workflow —
        capture a multi-step subagent process you just worked out. Overwrites a workflow
        of the same name.

        Args:
            name: Unique slug.
            description: One-line summary.
            steps: Ordered step objects: ``id``, ``subagent`` (a configured subagent),
                ``prompt`` (may reference {{inputs.x}} / {{steps.<id>.output}}), optional
                ``depends_on`` (earlier step ids; independent steps run in parallel), and
                optional ``gate`` (``human`` pauses the run for operator approval before
                this step runs). A ``kind: code`` step carries ``code`` + optional
                ``inputs``; a ``kind: tool`` step carries ``tool`` (one agent tool, run
                through execute_code's allowlist) + optional ``args`` ({name: template};
                a lone ``{{…}}`` reference passes its value as-is) instead of
                ``subagent``/``prompt``.
            inputs: Optional [{name, required?, default?}] (referenced as {{inputs.name}}).
            output: Optional final-output template (default = last step's output).
        """
        recipe: dict = {"name": name, "description": description, "version": 1, "steps": steps}
        if inputs:
            recipe["inputs"] = inputs
        if output:
            recipe["output"] = output
        errs = validate_recipe(recipe, known_subagents=sdk.subagent_types())
        if errs:
            return "Cannot save — the workflow is invalid: " + "; ".join(errs)
        try:
            path = _reg().save(recipe)
        except Exception as exc:  # noqa: BLE001 — readable tool error
            return f"Error saving workflow: {exc}"
        # Surface `gate: human` steps in the confirmation so the author knows the
        # saved recipe will park at them (the gate rides along verbatim in `steps`).
        gated = [str(s.get("id")) for s in steps if isinstance(s, dict) and s.get("gate") == "human"]
        gate_note = f" Gated step(s) {', '.join(gated)} will pause for operator approval when run." if gated else ""
        return (
            f"Saved workflow {name!r} ({len(steps)} step(s)) to {path}.{gate_note} "
            f"Run it with run_workflow({name!r}, ...)."
        )

    # ── graph-editing tools (ADR 0136 D5) ─────────────────────────────────────
    # Small edits to one saved recipe instead of rewriting it whole with save_workflow.
    # Each mutation runs on a deep copy (the registry hands out its cached dict) and is
    # saved only when the edited recipe validates. Like run_workflow/save_workflow they
    # carry no `access: read` metadata, so subagents never inherit them (ADR 0117).

    def _missing(name: str) -> str:
        names = _reg().names()
        return f"No workflow named {name!r}. Available: {', '.join(names) or '(none)'}."

    def _edit(name: str, mutate: Callable[[dict], str | None]) -> str:
        current = _reg().get(name)
        if current is None:
            return _missing(name)
        recipe = copy.deepcopy(current)
        if not isinstance(recipe.get("steps"), list):
            recipe["steps"] = []
        refusal = mutate(recipe)
        if refusal:
            return f"Not saved — {refusal}"
        errs = validate_recipe(recipe, known_subagents=sdk.subagent_types())
        if errs:
            return "Not saved — " + "; ".join(errs)
        try:
            _reg().save(recipe)
        except Exception as exc:  # noqa: BLE001 — readable tool error
            return f"Not saved — {exc}"
        return f"Saved workflow {name!r} ({len(recipe['steps'])} step(s))."

    def _find(recipe: dict, step_id: str) -> dict | None:
        return next((s for s in recipe["steps"] if isinstance(s, dict) and s.get("id") == step_id), None)

    def _deps(step: dict) -> list[str]:
        dep = step.get("depends_on")
        return [dep] if isinstance(dep, str) else [str(d) for d in (dep or [])]

    def _set_deps(step: dict, deps: list[str]) -> None:
        if deps:
            step["depends_on"] = deps
        else:
            step.pop("depends_on", None)

    @tool
    async def get_workflow(name: str) -> str:
        """Show a saved workflow recipe as YAML — its inputs, steps (id, kind, subagent,
        prompt/code/expr, depends_on, when, outputs, gate) and output template. Read it
        before editing with add/update/remove_workflow_step or connect/disconnect_workflow_steps.

        Args:
            name: The workflow name.
        """
        recipe = _reg().get(name)
        if recipe is None:
            return _missing(name)
        return yaml.safe_dump(recipe, sort_keys=False, allow_unicode=True)

    @tool
    async def add_workflow_step(name: str, step: dict, after: list[str] | None = None) -> str:
        """Append a step to a saved workflow. The edited recipe is validated and saved
        only if valid (otherwise the errors are returned and nothing changes).

        Args:
            name: The workflow name.
            step: The step object: ``id`` plus, by ``kind`` (default ``subagent``):
                ``subagent`` + ``prompt``; ``code`` (kind ``code``); ``tool`` + optional
                ``args`` {name: template} (kind ``tool``); ``expr`` (kind ``condition``). Optional ``depends_on``, ``when``, ``outputs``, ``gate``.
            after: Step ids this step runs after — merged into its ``depends_on``.
        """
        if not isinstance(step, dict):
            return "Not saved — 'step' must be an object."

        def mutate(recipe: dict) -> str | None:
            new = copy.deepcopy(step)
            deps = _deps(new)
            for a in after or []:
                if a not in deps:
                    deps.append(a)
            _set_deps(new, deps)
            recipe["steps"].append(new)
            return None

        return _edit(name, mutate)

    @tool
    async def update_workflow_step(name: str, step_id: str, changes: dict) -> str:
        """Change fields of one step in a saved workflow: ``changes`` is shallow-merged
        into the step, and a key set to null removes that field. A step's ``id`` cannot
        be changed (remove the step and add a new one instead). Saved only if valid.

        Args:
            name: The workflow name.
            step_id: The id of the step to change.
            changes: Fields to set (null removes a field).
        """
        if not isinstance(changes, dict):
            return "Not saved — 'changes' must be an object."

        def mutate(recipe: dict) -> str | None:
            target = _find(recipe, step_id)
            if target is None:
                return f"no step {step_id!r} in workflow {name!r}"
            if "id" in changes and changes["id"] != step_id:
                return "a step's id cannot be changed — remove the step and add a new one instead"
            for key, value in changes.items():
                if key == "id":
                    continue
                if value is None:
                    target.pop(key, None)
                else:
                    target[key] = copy.deepcopy(value)
            return None

        return _edit(name, mutate)

    @tool
    async def remove_workflow_step(name: str, step_id: str) -> str:
        """Remove a step from a saved workflow and drop it from every other step's
        ``depends_on``. If a remaining prompt, template or ``when`` still references
        the step, nothing is saved and the validation errors are returned.

        Args:
            name: The workflow name.
            step_id: The id of the step to remove.
        """

        def mutate(recipe: dict) -> str | None:
            if _find(recipe, step_id) is None:
                return f"no step {step_id!r} in workflow {name!r}"
            recipe["steps"] = [s for s in recipe["steps"] if not (isinstance(s, dict) and s.get("id") == step_id)]
            for s in recipe["steps"]:
                if isinstance(s, dict) and "depends_on" in s:
                    _set_deps(s, [d for d in _deps(s) if d != step_id])
            return None

        return _edit(name, mutate)

    @tool
    async def connect_workflow_steps(name: str, from_step: str, to_step: str) -> str:
        """Make ``to_step`` run after ``from_step`` (adds ``from_step`` to its
        ``depends_on``). Saved only if the result is valid (e.g. no cycle).

        Args:
            name: The workflow name.
            from_step: The upstream step id.
            to_step: The downstream step id.
        """

        def mutate(recipe: dict) -> str | None:
            target = _find(recipe, to_step)
            if target is None:
                return f"no step {to_step!r} in workflow {name!r}"
            deps = _deps(target)
            if from_step not in deps:
                deps.append(from_step)
            _set_deps(target, deps)
            return None

        return _edit(name, mutate)

    @tool
    async def disconnect_workflow_steps(name: str, from_step: str, to_step: str) -> str:
        """Remove the edge ``from_step`` → ``to_step`` (drops ``from_step`` from
        ``to_step``'s ``depends_on``). Saved only if the result is still valid.

        Args:
            name: The workflow name.
            from_step: The upstream step id.
            to_step: The downstream step id.
        """

        def mutate(recipe: dict) -> str | None:
            target = _find(recipe, to_step)
            if target is None:
                return f"no step {to_step!r} in workflow {name!r}"
            deps = _deps(target)
            if from_step not in deps:
                return f"step {to_step!r} does not depend on {from_step!r}"
            _set_deps(target, [d for d in deps if d != from_step])
            return None

        return _edit(name, mutate)

    registry.register_tools(
        [
            run_workflow,
            save_workflow,
            get_workflow,
            add_workflow_step,
            update_workflow_step,
            remove_workflow_step,
            connect_workflow_steps,
            disconnect_workflow_steps,
        ]
    )
    registry.register_workflow_dir(str(_RECIPES))

    # Operator API — the console Studio surface calls these.
    from fastapi import APIRouter, Body, HTTPException

    router = APIRouter()

    @router.get("/list")
    async def _list() -> dict:
        return {"workflows": _reg().list()}

    @router.post("/{name}/run")
    async def _run_route(name: str, body: dict = Body(default={})) -> dict:
        # Synchronous — blocks until the DAG completes. The Studio uses /start.
        try:
            return await _execute(_reg(), name, (body or {}).get("inputs") or {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/{name}/start")
    async def _start_route(name: str, body: dict = Body(default={})) -> dict:
        # The Studio's live-run shape: validate now, run detached, poll GET /runs/{id}.
        try:
            run_id = await _start_background(_reg(), name, (body or {}).get("inputs") or {}, notify=_notify)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"started": True, "run_id": run_id}

    @router.post("/save")
    async def _save(body: dict = Body(...)) -> dict:
        errs = validate_recipe(body, known_subagents=sdk.subagent_types())
        if errs:
            raise HTTPException(status_code=400, detail="invalid recipe: " + "; ".join(errs))
        path = _reg().save(body)
        return {"saved": True, "name": body.get("name"), "path": path}

    @router.post("/validate")
    async def _validate(body: dict = Body(...)) -> dict:
        # The builder's live validation — the same checks /save enforces, as data
        # instead of a 400, so the UI can show them inline while authoring.
        return {"errors": validate_recipe(body or {}, known_subagents=sdk.subagent_types())}

    @router.get("/runs")
    async def _runs() -> dict:
        # The Pending Gates queue — only PAUSED runs, each with its parked step's
        # rendered prompt + prior outputs. Empty list when nothing is gated.
        return {"runs": _list_paused_runs(_reg())}

    @router.get("/runs/all")
    async def _runs_all(limit: int = 50) -> dict:
        # Run history — summaries of every recorded run (any status), newest first.
        store = WorkflowRunStore(_writable_dir() / ".runs")
        return {"runs": store.recent(limit=limit)}

    @router.get("/runs/{run_id}")
    async def _run_get(run_id: str) -> dict:
        # One run's full record — the Studio's live-timeline polling target and its
        # history inspector (step graph, per-step status/timing, outputs, final envelope).
        store = WorkflowRunStore(_writable_dir() / ".runs")
        state = store.load(run_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"no run {run_id!r}")
        return state

    @router.post("/runs/{run_id}/resume")
    async def _resume_route(run_id: str, body: dict = Body(default={})) -> dict:
        body = body or {}
        action = body.get("action") or "approve"
        edits = body.get("edits") or {}
        if body.get("background"):
            # Studio shape: precheck now (a bad action/prompt or non-paused run 400s
            # without flipping anything), resume detached, poll GET /runs/{run_id}.
            store = WorkflowRunStore(_writable_dir() / ".runs")
            try:
                _resume_precheck(store, run_id, action, edits)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            async def _bg() -> None:
                try:
                    result = await _resume(_reg(), run_id, action, edits)
                except Exception:  # noqa: BLE001 — record already finished(FAILED)
                    log.exception("[workflows] background resume %s failed", run_id)
                    _notify("run-finished", {"run_id": run_id, "status": STATUS_FAILED})
                    return
                if result.get("paused"):
                    _notify("run-paused", {"run_id": run_id, "paused_step": result.get("paused_step")})
                else:
                    _notify(
                        "run-finished",
                        {"run_id": run_id, "status": STATUS_FAILED if result.get("failed") else STATUS_DONE},
                    )

            _spawn(_bg())
            return {"resumed": True, "run_id": run_id}
        try:
            return await _resume(_reg(), run_id, action, edits)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/rerun")
    async def _rerun_route(run_id: str, body: dict = Body(default={})) -> dict:
        store = WorkflowRunStore(_writable_dir() / ".runs")
        state = store.load(run_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"no run {run_id!r}")
        if state.get("status") not in (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED):
            raise HTTPException(status_code=400, detail="run must be done, failed or cancelled")
        reg = _reg()
        name = state["recipe_name"]
        try:
            recipe, _ = _prepare(reg, name, state["inputs"])
            step_id = (body or {}).get("step_id")
            step_ids = [step["id"] for step in recipe["steps"]]
            if not isinstance(step_id, str) or step_id not in step_ids:
                raise ValueError(f"no step {step_id!r} in workflow {name!r}")
            rerun = {step_id}
            while True:
                downstream = {
                    step["id"] for step in recipe["steps"] if rerun.intersection(_deps(step))
                }
                if downstream <= rerun:
                    break
                rerun.update(downstream)
            seed_outputs = {
                sid: output for sid, output in state.get("step_outputs", {}).items()
                if sid in step_ids and sid not in rerun
            }
            new_run_id = await _start_background(
                reg, name, state["inputs"], notify=_notify,
                seed_outputs=seed_outputs, seed_run_id=run_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "started": True, "run_id": new_run_id, "source_run_id": run_id,
            "rerun": [sid for sid in step_ids if sid in rerun],
        }

    # Step library (§6) — declared before `/{name}/recipe` and `/{name}` so the
    # literal `library` segment is matched here first.
    @router.get("/library")
    async def _library_list() -> dict:
        return {"steps": StepLibrary(_writable_dir()).list()}

    @router.post("/library")
    async def _library_save(body: dict = Body(...)) -> dict:
        body = body if isinstance(body, dict) else {}
        name = body.get("name")
        if not isinstance(name, str) or not LIBRARY_NAME_RE.match(name):
            raise HTTPException(
                status_code=400,
                detail="'name' must start with a letter and use only letters, digits, '_' or '-' (max 64)",
            )
        description = body.get("description") or ""
        if not isinstance(description, str):
            raise HTTPException(status_code=400, detail="'description' must be a string")
        step = body.get("step")
        errs = validate_library_step(step, known_subagents=sdk.subagent_types())
        if errs:
            raise HTTPException(status_code=400, detail="invalid step: " + "; ".join(errs))
        try:
            return StepLibrary(_writable_dir()).save(name, step, description)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.delete("/library/{name}")
    async def _library_delete(name: str) -> dict:
        try:
            return {"deleted": StepLibrary(_writable_dir()).delete(name)}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/{name}/recipe")
    async def _recipe(name: str) -> dict:
        # The FULL recipe document (prompts, output template, gates) — what the
        # builder loads to EDIT. `/list` stays a summary. Declared after the /runs
        # routes so a run id never resolves as a recipe name.
        recipe = _reg().get(name)
        if recipe is None:
            raise HTTPException(status_code=404, detail=f"no workflow named {name!r}")
        return {"recipe": recipe}

    @router.delete("/{name}")
    async def _delete(name: str) -> dict:
        return {"deleted": _reg().delete(name)}

    registry.register_router(router, prefix="/api/plugins/workflows")
