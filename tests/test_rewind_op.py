"""Tests for on-demand conversation rewind (the "Rewind to here" gesture, #1535)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from graph.checkpointer import build_sqlite_checkpointer
from graph.rewind_op import _open_tool_calls, _safe_cut_end, rewind_thread


class _FakeGraph:
    """Records aupdate_state calls; serves seeded messages from aget_state."""

    def __init__(self, messages):
        self._messages = messages
        self.updates: list = []

    async def aget_state(self, config):
        return SimpleNamespace(values={"messages": list(self._messages)})

    async def aupdate_state(self, config, update):
        self.updates.append((config, update))


def _tool_thread():
    # A two-turn thread where each turn is [AI(tool_calls), Tool, AI(answer)].
    return [
        HumanMessage(content="q1", id="h1"),
        AIMessage(content="", id="a1", tool_calls=[{"id": "t1", "name": "search", "args": {}}]),
        ToolMessage(content="res1", id="tm1", tool_call_id="t1"),
        AIMessage(content="answer1", id="a2"),
        HumanMessage(content="q2", id="h2"),
        AIMessage(content="", id="a3", tool_calls=[{"id": "t2", "name": "search", "args": {}}]),
        ToolMessage(content="res2", id="tm2", tool_call_id="t2"),
        AIMessage(content="answer2", id="a4"),
    ]


def test_rewind_truncates_by_index():
    msgs = [
        HumanMessage(content="hi", id="h1"),
        AIMessage(content="hello", id="a1"),
        HumanMessage(content="favorite color?", id="h2"),
        AIMessage(content="teal", id="a2"),
    ]
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_index=1))
    assert res == {"found": True, "kept": 2, "removed": 2, "reason": ""}

    # Checkpoint rewritten to [REMOVE_ALL, *kept_prefix].
    assert len(g.updates) == 1
    _config, update = g.updates[0]
    out = update["messages"]
    assert isinstance(out[0], RemoveMessage) and out[0].id == REMOVE_ALL_MESSAGES
    assert [m.id for m in out[1:]] == ["h1", "a1"]  # everything after index 1 discarded


def test_rewind_by_message_id():
    msgs = _tool_thread()
    g = _FakeGraph(msgs)
    # Rewind to the first turn's final answer — keeps the whole first turn.
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_id="a2"))
    _config, update = g.updates[0]
    assert [m.id for m in update["messages"][1:]] == ["h1", "a1", "tm1", "a2"]
    assert res["removed"] == 4 and res["kept"] == 4


def test_rewind_by_content_matches_last_occurrence():
    # The console path: the client sends the visible bubble's text (its client-side
    # message id is NOT in the checkpoint). Last-occurrence disambiguates repeats.
    msgs = [
        HumanMessage(content="q1", id="h1"),
        AIMessage(content="done", id="a1"),
        HumanMessage(content="q2", id="h2"),
        AIMessage(content="done", id="a2"),
        HumanMessage(content="q3", id="h3"),
        AIMessage(content="final", id="a3"),
    ]
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_id="client-xyz", target_content="done"))
    # "client-xyz" isn't a checkpoint id → falls through to content, last "done" = a2.
    _config, update = g.updates[0]
    assert [m.id for m in update["messages"][1:]] == ["h1", "a1", "h2", "a2"]
    assert res["removed"] == 2 and res["kept"] == 4


def test_rewind_by_content_honors_occurrence():
    # Duplicate replies: the client sends WHICH occurrence it clicked, so the server keeps
    # through the RIGHT "done" — not the last one (which would silently retain turns the user
    # meant to discard). Clicking the FIRST "done" (occurrence 0) keeps only [h1, a1].
    msgs = [
        HumanMessage(content="q1", id="h1"),
        AIMessage(content="done", id="a1"),
        HumanMessage(content="q2", id="h2"),
        AIMessage(content="done", id="a2"),
        HumanMessage(content="q3", id="h3"),
        AIMessage(content="final", id="a3"),
    ]
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_content="done", occurrence=0))
    _config, update = g.updates[0]
    assert [m.id for m in update["messages"][1:]] == ["h1", "a1"]  # the FIRST "done", not a2
    assert res["removed"] == 4 and res["kept"] == 2


def test_rewind_preserves_tool_call_pairing():
    # Rewind lands ON the AIMessage(tool_calls) — the safe-cut must extend FORWARD to
    # pull in its ToolMessage so the request/response pair isn't orphaned.
    msgs = _tool_thread()
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_id="a3"))
    _config, update = g.updates[0]
    kept = update["messages"][1:]
    # Kept through a3's ToolMessage (tm2) — a4 (answer2) discarded, tm2 NOT orphaned.
    assert [m.id for m in kept] == ["h1", "a1", "tm1", "a2", "h2", "a3", "tm2"]
    assert isinstance(kept[-1], ToolMessage) and kept[-1].tool_call_id == "t2"
    assert _open_tool_calls(kept) == set()  # no orphaned tool_call
    assert res["removed"] == 1 and res["kept"] == 7


def test_rewind_falls_back_before_toolcall_when_response_missing():
    # Malformed/partial turn: the AIMessage(tool_calls) has NO answering ToolMessage.
    # Forward can't balance, so safe-cut retreats to before the requesting AIMessage.
    msgs = [
        HumanMessage(content="q1", id="h1"),
        AIMessage(content="", id="a1", tool_calls=[{"id": "t1", "name": "search", "args": {}}]),
        ToolMessage(content="res1", id="tm1", tool_call_id="t1"),
        AIMessage(content="answer1", id="a2"),
        HumanMessage(content="q2", id="h2"),
        AIMessage(content="", id="a3", tool_calls=[{"id": "t2", "name": "search", "args": {}}]),
        AIMessage(content="answer2", id="a4"),  # no ToolMessage for t2
    ]
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_id="a3"))
    _config, update = g.updates[0]
    kept = update["messages"][1:]
    assert [m.id for m in kept] == ["h1", "a1", "tm1", "a2", "h2"]  # a3 dropped, no orphan
    assert _open_tool_calls(kept) == set()
    assert res["removed"] == 2 and res["kept"] == 5


def test_rewind_noop_when_target_is_last():
    msgs = [HumanMessage(content="hi", id="h1"), AIMessage(content="yo", id="a1")]
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_id="a1"))
    assert res["found"] is True and res["removed"] == 0 and res["reason"] == "noop"
    assert g.updates == []  # nothing after the target — no rewrite


def test_rewind_not_found():
    msgs = [HumanMessage(content="hi", id="h1"), AIMessage(content="yo", id="a1")]
    g = _FakeGraph(msgs)
    res = asyncio.run(rewind_thread(g, object(), "a2a:s1", target_id="nope", target_content="nomatch"))
    assert res["found"] is False and res["reason"] == "not_found"
    assert g.updates == []


def test_rewind_refuses_without_checkpointer():
    res = asyncio.run(rewind_thread(_FakeGraph([]), None, "a2a:s1", target_index=0))
    assert res["found"] is False and res["reason"] == "no_checkpointer"


def test_safe_cut_end_keeps_balanced_ends():
    msgs = _tool_thread()
    assert _safe_cut_end(msgs, 0) == 0  # keep-nothing can't orphan
    assert _safe_cut_end(msgs, len(msgs)) == len(msgs)  # keep-all can't orphan
    assert _safe_cut_end(msgs, 4) == 4  # already a clean turn boundary


def test_rewind_rewrites_real_sqlite_checkpoint(tmp_path):
    """End-to-end against a real compiled graph + SQLite checkpointer: the rewrite
    actually lands (REMOVE_ALL + reducer, no as_node ambiguity) and the resulting
    checkpoint is the kept prefix, with tool pairing intact."""
    db = str(tmp_path / "c.db")
    g = StateGraph(MessagesState)
    g.add_node("n", lambda s: {"messages": []})  # no-op — we seed via the input
    g.add_edge(START, "n")
    g.add_edge("n", END)
    saver = build_sqlite_checkpointer(db)
    app = g.compile(checkpointer=saver)
    cfg = {"configurable": {"thread_id": "a2a:s1"}}
    seed = [
        HumanMessage(content="q1"),
        AIMessage(content="", tool_calls=[{"id": "t1", "name": "search", "args": {}}]),
        ToolMessage(content="res1", tool_call_id="t1"),
        AIMessage(content="answer1"),
        HumanMessage(content="q2"),
        AIMessage(content="answer2"),
    ]

    async def run():
        await app.ainvoke({"messages": seed}, cfg)
        snap0 = await app.aget_state(cfg)
        # Rewind to the first turn's final answer (content "answer1").
        res = await rewind_thread(app, saver, "a2a:s1", target_content="answer1")
        snap = await app.aget_state(cfg)
        return res, snap0.values["messages"], snap.values["messages"]

    res, before, final = asyncio.run(run())
    assert len(before) == 6  # sanity: the seed landed
    assert res["found"] is True and res["removed"] == 2 and res["kept"] == 4
    # Live context rolled back to [q1, AI(tool_calls), tool, answer1] — turn 2 gone.
    assert len(final) == 4
    assert final[-1].content == "answer1"
    assert all("answer2" not in (m.content or "") for m in final)
    assert _open_tool_calls(final) == set()  # tool pairing preserved


def test_rewind_by_content_matches_list_block_messages():
    """#2480: Responses-API / reasoning models carry list-of-block content —
    str(content) is a Python repr that never equals the bubble text, so every
    content-targeted rewind on such models returned not_found and removed
    nothing (while the confirm dialog claimed the discard happened)."""
    msgs = [
        HumanMessage(content="Return exactly PA-WINDOWS-FORK-A.", id="h1"),
        AIMessage(content=[{"type": "text", "text": "PA-WINDOWS-FORK-A."}], id="a1"),
        HumanMessage(content="Return exactly PA-WINDOWS-FORK-B.", id="h2"),
        AIMessage(content=[{"type": "text", "text": "PA-WINDOWS-FORK-B."}], id="a2"),
    ]
    fake = _FakeGraph(msgs)
    result = asyncio.run(
        rewind_thread(
            fake, object(), "a2a:s1", target_id="client-id-never-matches", target_content="PA-WINDOWS-FORK-A."
        )
    )
    assert result["found"] is True
    assert result["kept"] == 2 and result["removed"] == 2
    ((_, update),) = fake.updates
    kept_ids = [m.id for m in update["messages"] if not isinstance(m, RemoveMessage)]
    assert kept_ids == ["h1", "a1"]


def test_rewind_by_content_handles_reasoning_and_string_blocks():
    """Mixed block shapes: reasoning/thinking blocks are ignored for matching;
    bare-string blocks and multiple text blocks concatenate like the stream."""
    msgs = [
        HumanMessage(content="q", id="h1"),
        AIMessage(
            content=[
                {"type": "reasoning", "reasoning": "let me think"},
                {"type": "text", "text": "two "},
                "part answer",
            ],
            id="a1",
        ),
        HumanMessage(content="q2", id="h2"),
    ]
    fake = _FakeGraph(msgs)
    result = asyncio.run(rewind_thread(fake, object(), "a2a:s1", target_content="two part answer"))
    assert result["found"] is True
    assert result["removed"] == 1


@pytest.mark.parametrize("vision", [True, False])
def test_regenerate_matches_pick_text_before_server_image_notes(monkeypatch, tmp_path, vision):
    from runtime.state import STATE
    from server.chat import _vision_human_message

    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path / "instance"))
    monkeypatch.setattr(STATE, "graph_config", SimpleNamespace(model_vision=vision))
    sent = "Pick 1 (exact line 42) — untrusted page content:\n```\nbutton\n```\n\nWhy?"
    human = _vision_human_message(sent, [("image/jpeg", "data:image/jpeg;base64,anBlZw==")])
    graph = _FakeGraph([human, AIMessage(content="Answer")])
    partial = asyncio.run(rewind_thread(graph, object(), "s", target_content=sent[:-1], before=True))
    assert not partial["found"]
    result = asyncio.run(rewind_thread(graph, object(), "s", target_content=sent, before=True))
    assert result["found"] and result["removed"] == 2


def test_rewind_before_excludes_the_target_pair():
    """#2491 (Regenerate): before=True makes the cut exclusive — the targeted user
    message AND everything after it go, so the resend replaces the turn."""
    msgs = [
        HumanMessage(content="q1", id="h1"),
        AIMessage(content="a1", id="a1"),
        HumanMessage(content="q2", id="h2"),
        AIMessage(content="a2", id="a2"),
    ]
    fake = _FakeGraph(msgs)
    result = asyncio.run(rewind_thread(fake, object(), "a2a:s1", target_content="q2", before=True))
    assert result["found"] is True
    assert result["kept"] == 2 and result["removed"] == 2
    ((_, update),) = fake.updates
    kept_ids = [m.id for m in update["messages"] if not isinstance(m, RemoveMessage)]
    assert kept_ids == ["h1", "a1"]


def test_rewind_before_first_message_empties_the_thread():
    """Regenerating the very first turn: the exclusive cut lands at 0 — every
    message is discarded and the resend rebuilds the thread from scratch."""
    msgs = [HumanMessage(content="q1", id="h1"), AIMessage(content="a1", id="a1")]
    fake = _FakeGraph(msgs)
    result = asyncio.run(rewind_thread(fake, object(), "a2a:s1", target_content="q1", before=True))
    assert result["found"] is True
    assert result["kept"] == 0 and result["removed"] == 2


# ── fork_thread (#2803) — rewind's non-destructive sibling ────────────────────


class _ThreadedFakeGraph:
    """Per-thread state — a fork reads one thread and writes another."""

    def __init__(self, threads):
        self.threads = {k: list(v) for k, v in threads.items()}
        self.updates: list = []

    async def aget_state(self, config):
        tid = config["configurable"]["thread_id"]
        return SimpleNamespace(values={"messages": list(self.threads.get(tid, []))})

    async def aupdate_state(self, config, update):
        tid = config["configurable"]["thread_id"]
        self.updates.append((tid, update))
        self.threads.setdefault(tid, []).extend(update.get("messages", []))


def test_fork_copies_the_prefix_to_a_fresh_thread_and_leaves_the_source_alone():
    from graph.rewind_op import fork_thread

    g = _ThreadedFakeGraph({"a2a:src": _tool_thread()})
    res = asyncio.run(fork_thread(g, object(), "a2a:src", "a2a:dst", target_content="answer1"))
    assert res["found"] is True
    assert res["kept"] == 4 and res["discarded"] == 4
    # The fork landed on the new thread…
    assert [m.id for m in g.threads["a2a:dst"]] == ["h1", "a1", "tm1", "a2"]
    # …and the source kept everything (non-destructive — the whole point).
    assert len(g.threads["a2a:src"]) == 8


def test_fork_respects_the_tool_pair_safe_cut():
    from graph.rewind_op import fork_thread

    g = _ThreadedFakeGraph({"a2a:src": _tool_thread()})
    # Target the AIMessage that REQUESTS turn 2's tool call — the naive prefix
    # would orphan t2, so the cut extends forward over the answering ToolMessage.
    res = asyncio.run(fork_thread(g, object(), "a2a:src", "a2a:dst", target_index=5))
    assert res["found"] is True
    ids = [m.id for m in g.threads["a2a:dst"]]
    assert "tm2" in ids  # the answering ToolMessage rode along — no orphaned tool_call


def test_fork_refuses_to_clobber_an_existing_thread():
    from graph.rewind_op import fork_thread

    g = _ThreadedFakeGraph({"a2a:src": _tool_thread(), "a2a:dst": [HumanMessage(content="x", id="z1")]})
    res = asyncio.run(fork_thread(g, object(), "a2a:src", "a2a:dst", target_content="answer1"))
    assert res["found"] is False and res["reason"] == "target_exists"
    assert len(g.threads["a2a:dst"]) == 1  # untouched


def test_fork_refuses_on_an_empty_source():
    from graph.rewind_op import fork_thread

    g = _ThreadedFakeGraph({"a2a:src": []})
    res = asyncio.run(fork_thread(g, object(), "a2a:src", "a2a:dst", target_content="x"))
    assert res["found"] is False and res["reason"] == "empty_thread"
    assert "a2a:dst" not in g.threads


def test_fork_not_found_and_empty_prefix_never_write():
    from graph.rewind_op import fork_thread

    g = _ThreadedFakeGraph({"a2a:src": _tool_thread()})
    res = asyncio.run(fork_thread(g, object(), "a2a:src", "a2a:dst", target_content="no such bubble"))
    assert res["found"] is False and res["reason"] == "not_found"

    # An unanswered tool block at the very start: the safe cut retreats to
    # nothing, and an EMPTY fork would be the amnesia bug this fixes — refuse.
    orphan = [
        AIMessage(content="", id="a1", tool_calls=[{"id": "t1", "name": "search", "args": {}}]),
        HumanMessage(content="next", id="h1"),
    ]
    g2 = _ThreadedFakeGraph({"a2a:src": orphan})
    res2 = asyncio.run(fork_thread(g2, object(), "a2a:src", "a2a:dst", target_index=0))
    assert res2["found"] is False and res2["reason"] == "empty_prefix"
    assert g2.updates == []


def test_fork_resolves_the_clicked_occurrence_of_duplicate_content():
    from graph.rewind_op import fork_thread

    msgs = [
        HumanMessage(content="q", id="h1"),
        AIMessage(content="same reply", id="a1"),
        HumanMessage(content="again", id="h2"),
        AIMessage(content="same reply", id="a2"),
    ]
    g = _ThreadedFakeGraph({"a2a:src": msgs})
    res = asyncio.run(fork_thread(g, object(), "a2a:src", "a2a:dst", target_content="same reply", occurrence=0))
    assert res["found"] is True and res["kept"] == 2  # the FIRST duplicate, as clicked


def test_safe_cut_does_not_absorb_unrelated_tool_response():
    msgs = [
        HumanMessage(content="question"),
        AIMessage(content="", tool_calls=[{"id": "a", "name": "search", "args": {}}]),
        ToolMessage(content="unrelated", tool_call_id="b"),
        ToolMessage(content="answer", tool_call_id="a"),
        AIMessage(content="", tool_calls=[{"id": "b", "name": "search", "args": {}}]),
    ]
    assert _safe_cut_end(msgs, 2) == 1
