"""A locked graph pass owns decisions by insertion order, even on a coarse clock."""

from datetime import UTC, datetime

import pytest

from graph.decisions import DecisionStore, turn_decision_payloads
from runtime.state import STATE

pytestmark = pytest.mark.platform_sensitive

WHOLE = datetime(2026, 12, 23, tzinfo=UTC)
FRACTION = WHOLE.replace(microsecond=125000)


@pytest.mark.parametrize("start,first_stamp", [
    pytest.param(WHOLE, WHOLE, id="same-tick"),
    pytest.param(WHOLE, FRACTION, id="whole-then-fraction"),
    pytest.param(FRACTION, WHOLE, id="fraction-then-whole"),
])
def test_turn_includes_only_new_pending_unpaused_asks_in_insertion_order(monkeypatch, start, first_stamp):
    monkeypatch.setattr("graph.decisions._notify_created", lambda rec: None)
    monkeypatch.setattr("graph.decisions._notify_closed", lambda rec: None)
    readings = iter([start, first_stamp])
    store = DecisionStore(":memory:", clock=lambda: next(readings, start))
    store.create("s", "Earlier", [], thread_id="t")
    mark = store.turn_mark()
    first = store.create("s", "First", [], thread_id="t")
    store.create("s", "Foreign", [], thread_id="other")
    store.create("s", "Paused", [], thread_id="t", interrupt_id="pause")
    closed = store.create("s", "Closed", [], thread_id="t")
    store.cancel(closed.id)
    second = store.create("s", "Second", [], thread_id="t")

    assert [rec.question for rec in store.pending_unpaused_after("t", mark)] == [first.question, second.question]


def test_completed_turn_cards_survive_an_empty_ledger_and_drop_on_read_failure(monkeypatch):
    store = DecisionStore(":memory:", clock=lambda: WHOLE)
    monkeypatch.setattr(STATE, "decision_store", store)
    monkeypatch.setattr("graph.decisions._notify_created", lambda rec: None)
    mark = store.turn_mark()
    rec = store.create("s", "Deploy?", [], thread_id="t")
    assert [card["decision_id"] for card in turn_decision_payloads("t", mark)] == [rec.id]

    def unavailable(*args):
        raise OSError("ledger unavailable")

    monkeypatch.setattr(store, "pending_unpaused_after", unavailable)
    assert turn_decision_payloads("t", mark) == []
