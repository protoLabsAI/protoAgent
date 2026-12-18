"""request_decision from an AGENT caller parks the turn so the calling agent gets the question.

When a peer agent drives the turn (fleet service token, federation), the decision would
otherwise land in this agent's operator ledger and the caller would never see it. The tool
then interrupts with the plain ``ask_human`` ``{"question": ...}`` shape (the A2A task goes
``input-required``), writes no ledger record, and hands the caller's resume value back to
the model. Human operators, in-process turns, open mode and unattended callers keep the
no-pause ledger record.

Driven on a real ``create_agent`` graph with an in-memory checkpoint, a scripted fake model
and an in-memory ``DecisionStore``.
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from a2a_impl import auth
from graph.config import LangGraphConfig
from graph.decisions import DecisionStore
from graph.middleware.request_context import request_metadata_scope, verified_principal_scope
from graph.state import ProtoAgentState
from runtime.state import STATE
from tools.lg_tools import get_all_tools

SESSION = "s-agent-caller"
ASK = {
    "question": "Which branch should I deploy?",
    "context": "Both passed CI.",
    "options": [
        "main",
        {"id": "release", "label": "Release branch", "description": "the tagged build", "recommended": True},
    ],
    "expires_in_minutes": 30,
    "default_option": "main",
}


class ScriptedModel(GenericFakeChatModel):
    """Fake chat model that replies from a script and keeps every call's input."""

    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


@pytest.fixture
def store(monkeypatch) -> DecisionStore:
    ledger = DecisionStore(":memory:")
    monkeypatch.setattr(STATE, "decision_store", ledger, raising=False)
    monkeypatch.setattr(STATE, "goal_controller", None, raising=False)
    monkeypatch.setattr("graph.decisions._notify_created", lambda rec: None, raising=False)
    return ledger


def _graph(monkeypatch, replies):
    config = LangGraphConfig(identity_name="peer-agent")
    monkeypatch.setattr(STATE, "graph_config", config, raising=False)
    tool = next(t for t in get_all_tools(graph_config=config) if t.name == "request_decision")
    model = ScriptedModel(messages=iter(replies), disable_streaming=True)
    model.seen = []
    graph = create_agent(model, tools=[tool], state_schema=ProtoAgentState, checkpointer=InMemorySaver())
    monkeypatch.setattr(STATE, "graph", graph)
    return graph, model


def _ask() -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "request_decision", "args": ASK, "id": "call-ask"}])


def _config() -> dict:
    return {"configurable": {"thread_id": f"a2a:{SESSION}:{uuid.uuid4().hex}", "session_id": SESSION}}


async def _run(graph, payload, config, principal, metadata=None):
    with ExitStack() as stack:
        if principal is not None:
            stack.enter_context(verified_principal_scope(principal))
        stack.enter_context(request_metadata_scope(metadata))
        return await graph.ainvoke(payload, config)


def _start(session=SESSION):
    return {"messages": [HumanMessage(content="deploy it")], "session_id": session}


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", ["fleet-service", "federation"])
async def test_agent_caller_gets_the_question_and_its_answer_continues_the_turn(store, monkeypatch, principal):
    graph, model = _graph(monkeypatch, [_ask(), AIMessage(content="Deploying the release branch.")])
    config = _config()
    await _run(graph, _start(), config, principal)

    snapshot = await graph.aget_state(config)
    (intr,) = snapshot.interrupts
    assert "kind" not in intr.value
    text = intr.value["question"]
    for part in ("Which branch should I deploy?", "Both passed CI.", "- main: main",
                 "- release: Release branch — the tagged build (recommended)", "one option id", "30 minutes"):
        assert part in text
    assert store.list() == []
    assert len(model.seen) == 1

    result = await _run(graph, Command(resume="release"), config, principal)
    tool_msg = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    assert tool_msg.content == "The calling agent answered: release"
    # The run went on to another model call, which saw the answer.
    assert len(model.seen) == 2
    assert model.seen[1][-1].content == "The calling agent answered: release"
    assert result["messages"][-1].content == "Deploying the release branch."
    assert not (await graph.aget_state(config)).interrupts
    assert store.list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", ["shared-operator-bearer", "device", None, "open/unknown"])
async def test_operator_and_in_process_callers_keep_the_ledger_record(store, monkeypatch, principal):
    monkeypatch.setattr(auth, "open_mode", lambda: True)
    graph, model = _graph(monkeypatch, [_ask(), AIMessage(content="I asked you which branch.")])
    config = _config()
    await _run(graph, _start(), config, principal)

    assert not (await graph.aget_state(config)).interrupts
    (rec,) = store.list(state="pending")
    assert rec.interrupt_id == "" and rec.question == "Which branch should I deploy?"
    assert len(model.seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("unattended", [True, "true"])
async def test_unattended_agent_caller_keeps_the_ledger_record(store, monkeypatch, unattended):
    graph, model = _graph(monkeypatch, [_ask(), AIMessage(content="I asked the operator.")])
    config = _config()
    await _run(graph, _start(), config, "fleet-service", {"unattended": unattended})

    assert not (await graph.aget_state(config)).interrupts
    (rec,) = store.list(state="pending")
    assert rec.interrupt_id == ""
    assert len(model.seen) == 2


def test_open_unknown_outside_open_mode_is_an_agent_caller(monkeypatch):
    from tools.lg_tools import _decision_goes_to_caller

    monkeypatch.setattr(auth, "open_mode", lambda: False)
    with verified_principal_scope("open/unknown"):
        assert _decision_goes_to_caller() is True
    monkeypatch.setattr(auth, "open_mode", lambda: True)
    with verified_principal_scope("open/unknown"):
        assert _decision_goes_to_caller() is False


def test_docstring_says_an_agent_callers_question_goes_to_that_agent():
    tool = next(t for t in get_all_tools(graph_config=LangGraphConfig()) if t.name == "request_decision")
    assert "When another agent called you, the question goes to that agent" in tool.description
