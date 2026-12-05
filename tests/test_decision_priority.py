"""Decision importance survives storage and orders the pending operator queue."""

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TypedDict

import pytest
from langgraph.graph import END, START, StateGraph

from graph.decisions import Decision, DecisionStore
from runtime.state import STATE
from tools.lg_tools import request_decision


@pytest.fixture
def store(monkeypatch):
    ledger = DecisionStore(":memory:")
    monkeypatch.setattr(STATE, "decision_store", ledger)
    monkeypatch.setattr("graph.decisions._notify_created", lambda rec: None)
    return ledger


@pytest.mark.parametrize("fields,expected", [
    ({}, "normal"),
    ({"priority": "high"}, "high"),
    ({"priority": "normal"}, "normal"),
    ({"priority": "low"}, "low"),
    ({"priority": "urgent"}, None),
    ({"priority": "HIGH"}, None),
    ({"priority": ""}, None),
])
def test_request_priority_is_validated_and_persisted(store, fields, expected):
    class ToolState(TypedDict):
        result: str

    def ask(state):
        return {"result": request_decision.invoke({
            "question": "Release?", "options": ["yes", "no"],
            "context": "Release is ready", "requires_pick": True,
            "state": {"session_id": "session"}, **fields,
        })}

    builder = StateGraph(ToolState)
    builder.add_node("ask", ask)
    builder.add_edge(START, "ask")
    builder.add_edge("ask", END)
    result = builder.compile().invoke({}, {"configurable": {"thread_id": "thread"}})["result"]
    if expected is None:
        assert result == "Error: priority must be low, normal or high"
        assert store.list() == []
        return
    rec, = store.list()
    assert result.startswith("Asked, waiting")
    assert store.get(rec.id).priority == rec.to_dict()["priority"] == expected
    assert (rec.session_id, rec.thread_id, rec.interrupt_id) == ("session", "thread", "")
    assert (rec.question, rec.context, rec.requires_pick) == ("Release?", "Release is ready", True)
    assert rec.option_ids() == ["yes", "no"]
    assert rec.state == "pending" and rec.expires_at is None


def test_existing_database_migrates_and_unknown_priority_reads_as_normal(tmp_path):
    path = tmp_path / "decisions.db"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE decisions (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, agent TEXT, question TEXT NOT NULL,
            options TEXT NOT NULL, created_at TEXT NOT NULL, state TEXT NOT NULL,
            answer TEXT, answered_at TEXT, expires_at TEXT, default_option TEXT
        )""")
        db.execute("INSERT INTO decisions VALUES ('old', 's', '', 'Release?', '[]', '', 'pending', NULL, NULL, NULL, NULL)")
    store = DecisionStore(path)
    assert store.get("old").to_dict()["priority"] == "normal"
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        columns = [r["name"] for r in db.execute("PRAGMA table_info(decisions)") if r["name"] != "priority"]
        row = db.execute(f"SELECT {', '.join(columns)} FROM decisions").fetchone()
        assert Decision.from_row(row).priority == "normal"
        db.execute("UPDATE decisions SET priority = 'future-value'")
    assert DecisionStore(path).get("old").priority == "normal"


def test_priority_precedes_expiry_and_age_but_does_not_reorder_history(store):
    now = datetime(2026, 12, 1, tzinfo=UTC)
    store._clock = lambda: now
    expected = {}
    created = []
    for priority in ("low", "normal", "high"):
        rows = []
        for expiry in (None, None, 10, 2, 2):
            now += timedelta(seconds=1)
            rec = store.create("s", "Release?", ["yes", "no"], priority=priority,
                               expires_in_minutes=expiry, default_option="no" if expiry else None)
            rows.append(rec.id)
            created.append(rec.id)
        expected[priority] = [rows[3], rows[4], rows[2], rows[0], rows[1]]
    pending = expected["high"] + expected["normal"] + expected["low"]
    assert [r.id for r in store.list(state="pending")] == pending
    assert [r.id for r in store.list(limit=2)] == pending[:2]
    for decision_id in created:
        store.answer(decision_id, "yes")
    assert [r.id for r in store.list(state="answered")] == created[::-1]
    assert [r.id for r in store.list()] == created[::-1]
