"""Break a no-progress tool loop.

An agent that re-issues the *same* tool call with the *same* arguments and gets
the *same* result, over and over, is stuck. It is NOT a dropped-stream bug — the
ToolMessages are right there in the history and the model received them (see the
`checkpoints.db` decode in #1446); the model simply isn't changing strategy. Left
alone it spins until the recursion limit, burning the whole turn budget.

This middleware watches the trailing run of identical ``(tool, args, result)``
round-trips at ``before_model``:

- at ``nudge_at`` it injects ONE guidance note — change approach or stop — and
  returns to the model (the recovery path);
- if the loop continues to ``stop_at`` it ends the turn with a short explanation
  instead of looping to the recursion limit.

It also catches a **cycle**: a job that checks, reports, and starts over repeats a few steps
rather than one call, and a live reading or a reworded report makes each pass look new. See
:func:`_cycle_period` for what counts.

It is a **no-op on any healthy / varied history**: a run only extends contiguously, right at
the tail. A real user message (mid-turn steering) breaks the run, as it should;
the middleware's own nudge does not (it carries a marker the scan skips).

Distinct from :class:`ToolCallRepairMiddleware`, which heals the *opposite* case —
an orphaned, *unanswered* tool_call. Here every call IS answered, identically.
"""

from __future__ import annotations

import json
from difflib import SequenceMatcher

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, ToolMessage

from graph.middleware.compaction import _is_system_thread
from graph.middleware.guard_notes import guard_note, is_guard_note

# Consecutive identical round-trips before we act. Generous on purpose: identical
# tool + args + result N times running is a strong "stuck" signal, but we leave
# headroom so a legitimate short repeat is never touched.
NUDGE_AT = 3
STOP_AT = 6

# The same, for a repeating cycle of 2 to MAX_CYCLE steps. Lower than STOP_AT because each
# repeat is several calls, and compaction trims a long loop's older repeats out of view.
CYCLE_NUDGE_AT = 3
CYCLE_STOP_AT = 5
MAX_CYCLE = 8
# When two passes' arguments are the same message reworded: each value that changed is at
# least this long and this alike (see `_same_message`).
MESSAGE_MIN_CHARS = 40
REWORDED_RATIO = 0.7

# Leading tag on our injected note — informative to the model only. The scan recognises
# our note by the message's guard tag (`guard_notes`), not this text, so the note does not
# break the round-trip run it measures and nothing a person types can pass for one.
NUDGE_MARK = "[stall-guard]"
GUARD = "stall"


def _tc_id(tc):
    return tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)


def _tc_name(tc):
    return tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)


def _tc_args(tc):
    return tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", None)


def _content(m) -> str:
    return m.content if isinstance(m.content, str) else str(m.content)


def _is_nudge(m) -> bool:
    return is_guard_note(m, GUARD)  # by tag, not text (#3556)


def _signature(msg, results: dict):
    """A hashable fingerprint of one assistant tool-call message + its answers:
    the sorted ``(tool, args_json)`` calls and the sorted result contents. Two
    units with equal signatures made the same calls and got the same results."""
    calls = tuple(
        sorted(
            (str(_tc_name(tc)), json.dumps(_tc_args(tc), sort_keys=True, default=str)) for tc in (msg.tool_calls or [])
        )
    )
    answers = tuple(sorted((results.get(_tc_id(tc)) or "") for tc in (msg.tool_calls or [])))
    return calls, answers


def _trailing_units(messages) -> list:
    """Signatures of the tool round-trips at the tail, newest first, back to the last real
    boundary (a user message or a plain answer). Empty when the tail is not a tool result."""
    msgs = messages or []
    results = {
        m.tool_call_id: _content(m) for m in msgs if isinstance(m, ToolMessage) and getattr(m, "tool_call_id", None)
    }

    i = len(msgs) - 1
    while i >= 0 and _is_nudge(msgs[i]):  # tolerate a trailing nudge (shouldn't happen)
        i -= 1
    # An active loop means we just ran tools — the tail is a ToolMessage block.
    if i < 0 or not isinstance(msgs[i], ToolMessage):
        return []

    units: list = []
    while i >= 0:
        if _is_nudge(msgs[i]):  # our own note never breaks the run it measures
            i -= 1
            continue
        if not isinstance(msgs[i], ToolMessage):
            break  # a real boundary (user message / plain answer) ends the loop
        j = i
        while j >= 0 and isinstance(msgs[j], ToolMessage):
            j -= 1  # peel the contiguous ToolMessage block
        if j < 0 or not getattr(msgs[j], "tool_calls", None):
            break  # results with no answering assistant tool_calls — give up scanning
        units.append(_signature(msgs[j], results))
        i = j - 1
    return units


def trailing_repeat(messages) -> tuple[int, str, str]:
    """Length of the trailing run of identical tool round-trips, plus the tool
    name and a result snippet for the message. ``0`` when the tail is not an
    active repeated-tool loop (e.g. a fresh user turn, a varied tail, or no tools).
    """
    units = _trailing_units(messages)
    if not units or not units[0][0]:
        return 0, "", ""
    last = units[0]
    n = 0
    for sig in units:
        if sig == last:
            n += 1
        else:
            break
    tool = last[0][0][0]
    snippet = (last[1][0] if last[1] else "")[:200]
    return n, tool, snippet


def _cycle_period(units: list, repeats: int) -> int:
    """Length of the step sequence the newest ``units`` have repeated ``repeats`` times, or 0.

    A cycle needs all three, compared step by step across every repeat: the same tools
    throughout; the same arguments in more than half the steps; and at least one step with
    the same arguments AND results. The rest may vary, so a report worded differently each
    time or a live reading that moves doesn't hide the loop, while work that changes what
    it calls (reading new files, an edit-and-test loop) is not one."""
    for period in range(2, MAX_CYCLE + 1):
        if len(units) < period * repeats:
            break
        steps = [units[pos : period * repeats : period] for pos in range(period)]
        if any(len({tuple(name for name, _ in calls) for calls, _ in step}) > 1 for step in steps):
            continue
        same_args = sum(len({calls for calls, _ in step}) == 1 for step in steps)
        if same_args * 2 > period and any(len(set(step)) == 1 for step in steps):
            return period
    return 0


def _same_message(older: str, newer: str) -> bool:
    """Whether two calls' JSON arguments differ only in prose that says much the same thing.

    Compared value by value, so a shared path or key can't make two different edits look
    alike, and a short value that changed always counts as different work."""
    a, b = json.loads(older), json.loads(newer)
    if not isinstance(a, dict) or not isinstance(b, dict) or a.keys() != b.keys():
        return False
    return all(
        isinstance(a[k], str)
        and isinstance(b[k], str)
        and min(len(a[k]), len(b[k])) >= MESSAGE_MIN_CHARS
        and SequenceMatcher(None, a[k], b[k], autojunk=False).ratio() >= REWORDED_RATIO
        for k in a
        if a[k] != b[k]
    )


def _repeats_a_message(units: list, period: int, repeats: int) -> bool:
    """Whether some step's arguments changed between passes, and every such change only
    reworded a message."""
    varied = False
    for pos in range(period):
        step = [calls for calls, _ in units[pos : period * repeats : period]]
        for newer, older in zip(step, step[1:], strict=False):
            for (_, new_args), (_, old_args) in zip(newer, older, strict=True):
                if new_args != old_args:
                    varied = True
                    if not _same_message(old_args, new_args):
                        return False
    return varied


def _should_end(units: list, period: int, repeats: int, unattended: bool) -> bool:
    """Whether a cycle is certain enough to end the turn, not just nudge.

    Either every pass was identical, arguments and results, or an unattended run (a
    scheduled job: nobody is there to press Stop) keeps sending the same message. Polling
    (sleep, check) and coding (edit, test, status) loops are neither."""
    if all(len(set(units[pos : period * repeats : period])) == 1 for pos in range(period)):
        return True
    return unattended and _repeats_a_message(units, period, repeats)


def _cycle_tools(units: list, period: int) -> str:
    names = [name for calls, _ in reversed(units[:period]) for name, _ in calls]
    return ", ".join(f"`{n}`" for n in dict.fromkeys(names))


class StallGuardMiddleware(AgentMiddleware):
    """Interrupt a no-progress loop — same tool + args + result, repeated — or a repeating
    cycle of steps. Nudges once, then ends the turn. No-op on healthy histories.
    """

    def __init__(self, *, nudge_at: int = NUDGE_AT, stop_at: int = STOP_AT):
        super().__init__()
        self.nudge_at = nudge_at
        self.stop_at = stop_at

    def _intervene(self, state):
        n, tool, snippet = trailing_repeat(state.get("messages") or [])
        if n >= self.stop_at:
            seen = f" (it keeps returning: {snippet!r})" if snippet else ""
            text = (
                f"I'm stopping because I'm stuck in a loop: I called `{tool}` {n} times in a "
                f"row with the same arguments and got the same result each time{seen}, so I'm "
                "not making progress. Rather than keep spinning, I'll pause here — could you "
                "point me at the right target or approach, or run it somewhere it works?"
            )
            return {"jump_to": "end", "messages": [AIMessage(content=text)]}
        if n == self.nudge_at:
            seen = f" ({snippet!r})" if snippet else ""
            note = (
                f"{NUDGE_MARK} You have called `{tool}` {n} times in a row with identical "
                f"arguments and received the same result each time{seen}. Repeating it will "
                "not help. Change your approach — different arguments, a different tool, or "
                "fix the underlying problem — or, if you cannot make progress, stop and tell "
                "the user what is blocking you and what you need. Do not issue that same call again."
            )
            return {"messages": [guard_note(GUARD, note)]}
        return self._intervene_cycle(_trailing_units(state.get("messages") or []), _is_system_thread(state))

    def _intervene_cycle(self, units: list, unattended: bool):
        period = _cycle_period(units, CYCLE_STOP_AT)
        if period and _should_end(units, period, CYCLE_STOP_AT, unattended):
            text = (
                f"I'm stopping because I'm stuck in a loop: I repeated the same {period} steps "
                f"({_cycle_tools(units, period)}) {CYCLE_STOP_AT} times in this turn. Any messages those "
                "steps sent went out each time."
            )
            return {"jump_to": "end", "messages": [AIMessage(content=text)]}
        period = _cycle_period(units, CYCLE_NUDGE_AT)
        # Only on the step that completes the cycle's Nth repeat, so the note is added once.
        if period and not _cycle_period(units[1:], CYCLE_NUDGE_AT):
            note = (
                f"{NUDGE_MARK} You have repeated the same {period} steps ({_cycle_tools(units, period)}) "
                f"{CYCLE_NUDGE_AT} times in this turn. If the task is done, don't run them or send that message "
                "again: give your final answer now. If you are blocked, say what is blocking you. Carry on "
                "only if each pass is making real progress."
            )
            return {"messages": [guard_note(GUARD, note)]}
        return None

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime):  # type: ignore[override]
        return self._intervene(state)

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):  # type: ignore[override]
        return self._intervene(state)
