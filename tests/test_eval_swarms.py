"""Offline scoring at the live benchmark's model boundary."""

from types import SimpleNamespace

import pytest

from evals import swarms
from graph import delegation_usage, sdk


def test_budgets_cover_edit_selection_and_optional_checks():
    case = swarms.CASES["changed"]
    assert [swarms.slots(case, mode) for mode in swarms.MODES] == [2, 5, 6, 9]
    assert [swarms.ceiling(case, mode) for mode in swarms.MODES] == [4, 8, 10, 12]
    for mode in swarms.MODES[1:]:
        req = swarms.request(case, mode, "test", 2, False)
        plan = swarms.Plan(tasks=req.tasks)
        assert swarms.slots(case, mode, initial_only=True) == plan.dispatches(req.peer_checks)
        assert bool(req.tasks[-1].needs) == (mode == "coordinated")


async def test_solo_edits_use_string_answers_and_require_complete_usage(monkeypatch):
    config = SimpleNamespace(model_profiles={})
    monkeypatch.setattr(sdk, "config", lambda: config)
    monkeypatch.setattr(sdk, "run_background_step", lambda work, **kw: work())
    usage = dict(model="test", output_tokens=12, input_tokens=100, cost_usd=0.01)

    async def response(*args, profile, **kwargs):
        assert config.model_profiles[profile].max_tokens == swarms.BUDGET // 4
        delegation_usage.note([usage] if usage else [])
        return next(answers)

    monkeypatch.setattr(sdk, "run_subagent", response)

    async def run():
        return await swarms.trial(None, "changed", "solo", "provider:test", 2, False)

    pair = ['{"summary":"25","files":{}}', '{"summary":"23","files":{}}']
    answers = iter(pair)
    accepted = await run()
    assert accepted["accepted"] and accepted["initial_correct"] and accepted["repeated"] == 1
    answers = iter([pair[0], '{"summary":"30","files":{}}'])
    miss = await run()
    assert miss["unsupported_change"] and not miss["accepted"]
    assert swarms.summary([accepted, miss])["cost_per_accepted"] == pytest.approx(0.04)
    answers = iter(['{"summary":25}', *pair])
    corrected = await run()
    assert corrected["accepted"] and corrected["calls"] == 3 and corrected["repeated"] == 1
    usage.clear()
    answers = iter(pair)
    unknown = await run()
    assert unknown["correct"] and not unknown["accepted"]
    assert swarms.summary([accepted, unknown])["cost_usd"] is None
