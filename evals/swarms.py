"""Opt-in live benchmark. Run as a separate process with python -m evals.swarms.

Uses the selected instance's configured model connection. Only synthetic fixtures
leave the process. Ordinary host model tracing and provider charges still apply.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from background import BackgroundManager, BackgroundStore
from graph import delegation_usage, sdk
from graph.config import GenerationProfile, LangGraphConfig
from graph.plugins.registry import PluginRegistry
from graph.subagents.config import SUBAGENT_REGISTRY
from infra.paths import instance_paths
from plugins import swarms
from plugins.swarms.engine import ACTIVE, InvalidReply, Run, Swarms, dispatch
from plugins.swarms.plan import Assignment, Change, Plan, Request

MODES = ("solo", "independent", "coordinated", "peers")
# Same maximum generated tokens for each strategy. The divisor covers the largest
# complete schedule, including both reviews after the operator changes an input.
BUDGET = 3600
FORMAT = 'For the final answer put only the total as a string of decimal digits in summary (for example "42"). No files.'
BUS = (
    "Red has 26 seats. 14 reserved, then 3 reservations cancelled.",
    "Blue has 34 seats. 22 reserved. Two other seats unusable.",
)
# Reusable calculation rule from the verified two-bus pilot, without its answer.
RULE = "Compute capacity minus unusable seats minus active bookings per bus. Remove cancellations from bookings once."


@dataclass(frozen=True)
class Case:
    goal: str
    parts: tuple[str, ...]
    expected: int
    shared: bool = False
    update: str = ""
    initial: int | None = None


CASES = {
    "trivial": Case("Sum the two numbers.", ("First number 2.", "Second number 3."), 5),
    "shared": Case("How many seats remain across both buses in total?", BUS, 25, True),
    "split": Case("How many seats remain across both buses in total?", BUS, 25),
    "seeded": Case("How many seats remain across both buses in total? A prior draft claims 30. Verify it.", BUS, 25),
    "changed": Case(
        "How many seats remain across both buses in total?",
        BUS,
        23,
        update="Two more Red seats were booked.",
        initial=25,
    ),
    "transfer": Case(
        "How many seats remain across both buses in total?",
        (
            "Red has 52 seats, 19 bookings, 4 of those cancelled.",
            "Blue has 42 seats, 21 bookings and 3 broken unreserved seats.",
        ),
        55,
    ),
    "four": Case("Sum all subtotals.", ("A is 3+4.", "B is 6-1.", "C is 3*5.", "D is 11-4."), 34),
}


def request(case, mode, model, concurrency, skill):
    goal = f"{case.goal} {FORMAT}"
    if skill:
        goal += " " + RULE
    if case.shared and mode != "solo":
        goal += " " + " ".join(case.parts)
    tasks = []
    for i, part in enumerate(case.parts):
        needs = [t["id"] for t in tasks] if mode == "coordinated" and i == len(case.parts) - 1 else []
        prompt = (f"Handle only bus {i + 1} in order." if case.shared else part) + (
            " Combine with prerequisites to get the total." if needs else " Show the calculation and your subtotal."
        )
        tasks.append(dict(id=f"part{i}", prompt=prompt, needs=needs))
    return Request(
        goal=goal,
        tasks=tasks,
        peer_checks=mode == "peers",
        concurrency=concurrency,
        worker_model=model,
        lead_model=model,
    )


def slots(case, mode, *, initial_only=False):
    rounds = 2 if case.update and not initial_only else 1
    if mode == "solo":
        return rounds
    n = len(case.parts)
    # An edit to part0 keeps all unaffected drafts. A coordinated last worker
    # reruns, and peer checks can each repeat once.
    extra = {"independent": 2, "coordinated": 3, "peers": n + 2}
    return n + 1 + (n if mode == "peers" else 0) + (extra[mode] if rounds == 2 else 0)


def ceiling(case, mode):
    # Every worker can correct once per assignment revision. Further self-repair is
    # not funded, so every strategy keeps a matched budget.
    rounds = 2 if case.update else 1
    if mode == "solo":
        return 2 * rounds
    corrections = len(case.parts) + (rounds - 1) * (2 if mode == "coordinated" else 1)
    return slots(case, mode) + corrections


async def solo(req, case):
    # Same worker dispatch, string contract and single validation retry as the teams.
    run = Run(goal=req.goal, worker_model=req.worker_model)
    run.install(Plan(tasks=[Assignment(id="solo", prompt=" ".join(case.parts) + " " + FORMAT)]))
    row = run.rows["solo"]
    for update in ["", case.update] if case.update else [""]:
        row.feedback = update
        row.state = "running"
        for attempt in range(2):
            row.attempt += 1
            run.record("started", "solo", task_id=f"{run.id}:{row.attempt}")
            try:
                row.previous = await sdk.run_background_step(lambda: dispatch(run, "solo", None), timeout=240)
                break
            except InvalidReply as exc:
                if attempt:
                    raise
                row.feedback = (row.feedback + "\n" + str(exc)).strip()
        yield row.previous.summary


async def team(service, req, case):
    rid = service.create(req).id
    for update in ["", case.update] if case.update else [""]:
        if update:
            service.change(rid, Change(action="steer", target="part0", revision=1, prompt=update))
        while (run := service.runs[rid]).state in ACTIVE:
            await asyncio.sleep(0.02)
        if run.state != "done":
            raise RuntimeError(
                "review" if run.state == "blocked" and all(r.result for r in run.rows.values()) else "worker"
            )
        yield run.summary


def measured_sum(rows, key):
    if rows and all(isinstance(r.get(key), (int, float)) for r in rows):
        return round(sum(r[key] for r in rows), 8)
    return None


async def trial(service, name, mode, model, concurrency, skill):
    case = CASES[name]
    req = request(case, mode, model, concurrency, skill)
    limit = ceiling(case, mode)
    profile = "swarm_benchmark"
    sdk.config().model_profiles[profile] = GenerationProfile(max_tokens=BUDGET // limit)
    invoke = sdk.run_subagent
    rows, answers = [], []
    calls = initial_calls = 0

    async def measure(*args, **kwargs):
        nonlocal calls
        if calls >= limit:
            raise ValueError("Dispatch ceiling reached")
        calls += 1
        with delegation_usage.collect() as usage:
            try:
                return await invoke(*args, **kwargs, profile=profile)
            finally:
                rows.extend(usage)

    start = time.monotonic()
    failure = None
    with patch.object(sdk, "run_subagent", measure):
        try:
            stream = solo(req, case) if mode == "solo" else team(service, req, case)
            async for answer in stream:
                if not answers:
                    initial_calls = calls
                answers.append(answer.strip())
        except Exception as exc:
            failure = (
                str(exc) if isinstance(exc, RuntimeError) and str(exc) in {"review", "worker"} else type(exc).__name__
            )
    elapsed = round(time.monotonic() - start, 3)
    # Count an edit even if its review subsequently blocked.
    edited = bool(case.update and answers)
    complete = len(rows) == calls and calls > 0
    output = measured_sum(rows, "output_tokens") if complete else None
    models = sorted({r.get("model", "") for r in rows})
    valid = (
        output is not None
        and all(r["output_tokens"] <= BUDGET // limit for r in rows)
        and models == [model.split(":")[-1]]
    )
    correct = not failure and answers[-1:] == [str(case.expected)]
    return dict(
        case=name,
        mode=mode,
        skill=skill,
        concurrency=concurrency,
        models=models,
        answers=answers,
        correct=correct,
        accepted=correct and valid,
        failure=failure,
        valid_usage=valid,
        initial_correct=answers[:1] == [str(case.initial)] if case.update else None,
        unsupported_change=bool(
            case.update
            and len(answers) == 2
            and answers[0] == str(case.initial)
            and answers[1] not in (answers[0], str(case.expected))
        ),
        interventions=int(edited),
        calls=calls,
        repeated=calls - initial_calls if edited else 0,
        seconds=elapsed,
        max_output_tokens=BUDGET,
        output_tokens=output,
        input_tokens=measured_sum(rows, "input_tokens") if complete else None,
        cost_usd=measured_sum(rows, "cost_usd") if complete else None,
    )


def summary(results):
    accepted = sum(r["accepted"] for r in results)
    spend = measured_sum(results, "cost_usd")
    return dict(
        trials=len(results),
        accepted=accepted,
        seconds=measured_sum(results, "seconds"),
        cost_usd=spend,
        cost_per_accepted=round(spend / accepted, 6) if accepted and spend is not None else None,
    )


async def main(args):
    sdk.STATE.graph_config = LangGraphConfig.from_yaml(instance_paths().config_yaml)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        reg = PluginRegistry("swarms", root)
        swarms.register(reg)
        SUBAGENT_REGISTRY.update({role.name: role for role in reg.subagents})
        sdk.STATE.background_mgr = BackgroundManager(
            agent_name="eval",
            invoke_url="http://localhost:0",
            store=BackgroundStore(str(root / "jobs.db")),
            max_concurrency=4,
        )
        service = Swarms(root, dict)
        await service.start()
        results = []
        try:
            for i in range(args.repeat):
                for name in args.cases:
                    modes = args.modes[i % len(args.modes) :] + args.modes[: i % len(args.modes)]
                    for mode in modes:
                        for width in [1, 2, 4] if name == "four" and mode != "solo" else [2]:
                            for skill in [False, True] if name == "transfer" else [False]:
                                row = await trial(service, name, mode, args.model, width, skill)
                                results.append(row)
                                print(json.dumps(row), flush=True)
        finally:
            await service.stop()
    for mode in args.modes:
        baseline = [r for r in results if r["mode"] == mode and r["concurrency"] == 2 and not r["skill"]]
        print(json.dumps(dict(mode=mode, summary=summary(baseline))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Qualified chat model with max_tokens support")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--cases", choices=list(CASES), nargs="+", default=list(CASES))
    parser.add_argument("--modes", choices=MODES, nargs="+", default=list(MODES))
    args = parser.parse_args()
    if args.repeat < 1 or args.model.lower().startswith("acp:"):
        parser.error("Use a positive repeat count and a chat model")
    asyncio.run(main(args))
