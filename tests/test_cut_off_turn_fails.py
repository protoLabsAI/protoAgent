"""A turn whose last reply hit the output limit with nothing said is a failed turn (#6134).

It used to end as completed, with an earlier tool's raw output as its answer. Real lead graph
and both real drivers; only the model is faked.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

THINKING = [{"type": "thinking", "thinking": "hm " * 2000}]
CUT = {"stop_reason": "max_tokens"}


class _Fake(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        m = next(self.messages)
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=m.content, tool_calls=m.tool_calls, response_metadata=m.response_metadata)
        )


def _install(monkeypatch, last: AIMessage):
    import runtime.state as rs
    from graph.agent import create_agent_graph
    from graph.config import LangGraphConfig
    from langgraph.checkpoint.memory import MemorySaver

    call = {"name": "current_time", "args": {}, "id": "c1", "type": "tool_call"}
    fake = _Fake(messages=iter([AIMessage(content="", tool_calls=[call]), last]))
    with patch("graph.agent.create_llm", lambda *a, **k: fake):
        graph = create_agent_graph(LangGraphConfig(), include_subagents=False, checkpointer=MemorySaver())
    monkeypatch.setattr(rs.STATE, "graph", graph, raising=False)
    monkeypatch.setattr(rs.STATE, "goal_controller", None, raising=False)
    monkeypatch.setattr(rs.STATE, "graph_config", LangGraphConfig(), raising=False)


async def _stream(session: str) -> list[tuple]:
    from server.chat import _chat_langgraph_stream

    return [f async for f in _chat_langgraph_stream("what time is it?", session)]


@pytest.mark.asyncio
async def test_streaming_turn_fails(monkeypatch):
    _install(monkeypatch, AIMessage(content=THINKING, response_metadata=CUT))
    frames = await _stream("cut-stream")
    assert "output limit" in dict(frames)["error"]
    assert not [f for f in frames if f[0] == "done"]


@pytest.mark.asyncio
async def test_non_streaming_turn_fails(monkeypatch):
    from server.chat import chat

    _install(monkeypatch, AIMessage(content=THINKING, response_metadata=CUT))
    out = await chat("what time is it?", "cut-sync")
    assert out[0]["error"]["exception"] == "ReplyCutOff"
    assert "output limit" in out[0]["content"]


@pytest.mark.asyncio
async def test_a_cut_reply_with_text_is_still_an_answer(monkeypatch):
    _install(monkeypatch, AIMessage(content="It is noon", response_metadata=CUT))
    assert dict(await _stream("cut-text"))["done"] == "It is noon"


@pytest.mark.asyncio
async def test_a_quiet_turn_that_was_not_cut_still_completes(monkeypatch):
    _install(monkeypatch, AIMessage(content=THINKING, response_metadata={"stop_reason": "end_turn"}))
    assert "done" in dict(await _stream("quiet"))
