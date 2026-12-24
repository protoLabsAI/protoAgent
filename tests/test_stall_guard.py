"""StallGuardMiddleware — breaks a no-progress tool loop (#1446)."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from graph.middleware.guard_notes import guard_note
from graph.middleware.stall_guard import NUDGE_MARK, StallGuardMiddleware, trailing_repeat

_DEFAULT_ARGS = {"project": "workspace", "command": "gh repo view"}


def _roundtrip(i: int, *, args=None, result="no default repo", tool="run_command"):
    cid = f"call_{i}"
    ai = AIMessage(
        content="",
        tool_calls=[{"name": tool, "args": args or _DEFAULT_ARGS, "id": cid, "type": "tool_call"}],
    )
    return [ai, ToolMessage(content=result, tool_call_id=cid)]


def _history(n: int, **kw):
    msgs = [HumanMessage(content="file the issue")]
    for i in range(n):
        msgs += _roundtrip(i, **kw)
    return msgs


def _mw():
    return StallGuardMiddleware(nudge_at=3, stop_at=6)


# ── nudge / stop thresholds ──────────────────────────────────────────────────


def test_below_threshold_is_noop():
    assert _mw().before_model({"messages": _history(2)}, None) is None


def test_nudge_fires_once_at_threshold():
    out = _mw().before_model({"messages": _history(3)}, None)
    assert out is not None and "jump_to" not in out
    assert out["messages"][0].content.startswith(NUDGE_MARK)


def test_nudge_does_not_refire_above_threshold():
    # 4 identical round-trips with no intervening note → past the nudge point,
    # not yet the stop point → no-op (the nudge already fired at 3).
    assert _mw().before_model({"messages": _history(4)}, None) is None


def test_stop_ends_the_turn_at_threshold():
    out = _mw().before_model({"messages": _history(6)}, None)
    assert out is not None and out.get("jump_to") == "end"
    assert isinstance(out["messages"][0], AIMessage)
    assert "loop" in out["messages"][0].content.lower()


# ── the nudge marker must not break the run it measures ──────────────────────


def test_injected_nudge_does_not_reset_the_count():
    # 3 round-trips, our nudge, then 3 more identical round-trips → a true run of 6.
    msgs = _history(3) + [guard_note("stall", f"{NUDGE_MARK} change approach")]
    for i in range(3, 6):
        msgs += _roundtrip(i)
    out = _mw().before_model({"messages": msgs}, None)
    assert out is not None and out.get("jump_to") == "end"


def test_a_user_message_that_starts_with_the_tag_still_breaks_the_run():
    # #3556: recognised by tag, not text — a person typing "[stall-guard] …" is a person.
    msgs = _history(3) + [HumanMessage(content=f"{NUDGE_MARK} I saw that note — try the other repo")]
    for i in range(3, 6):
        msgs += _roundtrip(i)
    out = _mw().before_model({"messages": msgs}, None)
    assert out is None or out.get("jump_to") != "end"  # only 3 identical calls since the person spoke


def test_real_user_message_breaks_the_run():
    # A genuine user message mid-loop resets the run: only the 3 after it count.
    msgs = _history(3) + [HumanMessage(content="actually, try the other repo")]
    for i in range(3, 6):
        msgs += _roundtrip(i)
    out = _mw().before_model({"messages": msgs}, None)
    assert out is not None and out.get("jump_to") is None  # nudge, not stop
    assert out["messages"][0].content.startswith(NUDGE_MARK)


# ── only fires on a genuine stall ────────────────────────────────────────────


def test_varied_results_are_not_a_stall():
    msgs = [HumanMessage(content="go")]
    for i in range(6):
        msgs += _roundtrip(i, result=f"different result {i}")
    assert _mw().before_model({"messages": msgs}, None) is None


def test_varied_args_are_not_a_stall():
    msgs = [HumanMessage(content="go")]
    for i in range(6):
        msgs += _roundtrip(i, args={"project": "workspace", "command": f"ls dir{i}"})
    assert _mw().before_model({"messages": msgs}, None) is None


def test_fresh_user_turn_after_loop_is_noop():
    # Tail is a new HumanMessage (not a tool block) → no active loop.
    msgs = _history(6) + [HumanMessage(content="new question")]
    assert _mw().before_model({"messages": msgs}, None) is None


def test_empty_history_is_noop():
    assert _mw().before_model({"messages": []}, None) is None
    assert trailing_repeat([]) == (0, "", "")


def test_trailing_repeat_reports_tool_and_snippet():
    n, tool, snippet = trailing_repeat(_history(4))
    assert n == 4 and tool == "run_command" and snippet == "no default repo"


# ── async path mirrors sync ──────────────────────────────────────────────────


async def test_async_before_model_matches_sync():
    mw = _mw()
    out = await mw.abefore_model({"messages": _history(6)}, None)
    assert out is not None and out.get("jump_to") == "end"


# ── a repeating cycle of steps ───────────────────────────────────────────────


def _sweep(i: int):
    """One pass of a check-and-report job: a moving reading, steady checks, a reworded post."""
    return [
        *_roundtrip(3 * i, tool="alerts", args={"q": "all"}, result=f"disk low; gpu at {360 + i}W"),
        *_roundtrip(3 * i + 1, tool="containers", args={"q": "ps"}, result="65 up"),
        *_roundtrip(3 * i + 2, tool="send", args={"text": f"Disk is still low on the models drive; gpu at {360 + i}W. Waiting for approval."}, result=f"posted {i}"),
    ]


def _run_guard(passes: int, session_id: str = "job:abc"):
    """Feed the sweeps one round-trip at a time, applying the guard's notes; (nudges, stop step)."""
    mw, msgs, nudges = _mw(), [HumanMessage(content="run the sweep")], 0
    for i in range(passes):
        trips = _sweep(i)
        for step in range(3):
            msgs += trips[2 * step : 2 * step + 2]
            out = mw.before_model({"messages": msgs, "session_id": session_id}, None)
            if out and out.get("jump_to") == "end":
                return nudges, 3 * i + step + 1, out["messages"][0].content
            if out:
                nudges += 1
                msgs += out["messages"]
    return nudges, None, ""


def test_a_repeating_cycle_is_nudged_once_then_stopped():
    assert _run_guard(2) == (0, None, "")
    assert _run_guard(4)[:2] == (1, None)
    nudges, stopped_at, text = _run_guard(20)
    assert (nudges, stopped_at) == (1, 15)
    assert "`alerts`, `containers`, `send`" in text


def test_edit_and_test_loop_is_not_a_cycle():
    msgs = [HumanMessage(content="fix it")]
    for i in range(10):
        msgs += _roundtrip(2 * i, tool="edit", args={"text": f"try {i}"}, result="ok")
        msgs += _roundtrip(2 * i + 1, tool="run_command", args={"command": "pytest"}, result="1 failed")
        assert _mw().before_model({"messages": msgs}, None) is None


def test_a_cycle_whose_results_all_change_is_not_a_stall():
    msgs = [HumanMessage(content="watch the deploy")]
    for i in range(10):
        msgs += _roundtrip(2 * i, tool="status", result=f"{i}0%")
        msgs += _roundtrip(2 * i + 1, tool="logs", result=f"line {i}")
        assert _mw().before_model({"messages": msgs}, None) is None


def test_a_chat_repeating_a_message_is_nudged_but_not_ended():
    assert _run_guard(12, "chat-1") == (1, None, "")


def test_a_cycle_with_nothing_changing_is_ended_anywhere():
    mw, msgs = _mw(), [HumanMessage(content="go")]
    for i in range(5):
        msgs += _roundtrip(2 * i, tool="a", result="x") + _roundtrip(2 * i + 1, tool="b", result="y")
    assert mw.before_model({"messages": msgs, "session_id": "chat-1"}, None)["jump_to"] == "end"


_BODY = "def total(rows):\n    return sum(row.qty * row.price for row in rows if row.qty > {})\n"


@pytest.mark.parametrize("session_id", ["chat-1", "job:abc"])
@pytest.mark.parametrize(
    "steps",
    [
        # a short change next to a long shared path
        lambda i: [("edit", {"path": "src/graph/middleware/x.py", "new": f"LIMIT = {i}"}, "ok")],
        # the same long text, with a different line replaced each time
        lambda i: [("edit", {"line": i, "new": _BODY.format(i)}, "ok")],
        # polling: nothing is sent, the reading moves
        lambda i: [("sleep", {"s": 60}, "done"), ("checks", {"pr": 1}, f"{i} of 20 passed")],
    ],
)
def test_working_loops_are_nudged_at_most(steps, session_id):
    mw, msgs, nudges, n = _mw(), [HumanMessage(content="go")], 0, 0
    for i in range(12):
        trips = steps(i) + [("run", {"c": "pytest"}, f"{40 - i} failed"), ("run", {"c": "git status"}, " M a.py")]
        for tool, args, result in trips:
            n += 1
            msgs += _roundtrip(n, tool=tool, args=args, result=result)
            out = mw.before_model({"messages": msgs, "session_id": session_id}, None)
            assert not (out and out.get("jump_to"))
            if out:
                nudges += 1
                msgs += out["messages"]
    assert nudges == 1
