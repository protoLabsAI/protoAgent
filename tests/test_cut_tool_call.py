"""A reply that hits the output limit mid-argument must not run that call.

Driven through the real lead graph: only the model is faked. The partial JSON of a cut call is
repaired into a valid-looking one, so without the guard ``save_file`` below saves half a file.
"""

from __future__ import annotations

from typing import Annotated
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from graph.middleware.cut_tool_call import REFUSAL


class _Fake(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        # The stock fake streams nothing for a reply that is only a tool call.
        m = next(self.messages)
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=m.content, tool_calls=m.tool_calls, response_metadata=m.response_metadata)
        )


def _call(cid: str, text: str) -> dict:
    return {"name": "save_file", "args": {"content": text}, "id": cid, "type": "tool_call"}


async def _run(meta: dict, calls: list[dict]):
    from graph.agent import create_agent_graph
    from graph.config import LangGraphConfig

    saved: list[str] = []

    @tool
    def save_file(content: str, state: Annotated[dict, InjectedState]) -> str:
        """Save a file."""
        saved.append(content)
        return "saved"

    replies = [AIMessage(content="", tool_calls=calls, response_metadata=meta), AIMessage(content="done")]
    fake = _Fake(messages=iter(replies))
    with patch("graph.agent.create_llm", lambda *a, **k: fake):
        graph = create_agent_graph(LangGraphConfig(), include_subagents=False, extra_tools=[save_file])
    events, result = [], None
    async for ev in graph.astream_events({"messages": [HumanMessage("go")], "session_id": "s"}, {"recursion_limit": 200}, version="v2"):
        if ev["event"] in ("on_tool_start", "on_tool_end") and ev["name"] == "save_file":
            events.append(ev["event"])
        if ev["event"] == "on_chain_end" and not ev.get("parent_ids"):
            result = ev["data"]["output"]
    return saved, events, [m for m in result["messages"] if isinstance(m, ToolMessage)], result["messages"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [{"stop_reason": "max_tokens"}, {"finish_reason": "length"}])
async def test_cut_call_is_refused_and_the_turn_goes_on(meta):
    saved, events, results, last = await _run(meta, [_call("c1", "<html>half")])
    assert saved == []
    assert [(r.status, r.content) for r in results] == [("error", REFUSAL)]
    assert events == ["on_tool_start", "on_tool_end"]  # the console card settles
    assert last.content == "done"


@pytest.mark.asyncio
async def test_only_the_last_call_of_a_cut_reply_is_refused():
    saved, _, results, _ = await _run({"stop_reason": "max_tokens"}, [_call("c1", "whole"), _call("c2", "hal")])
    assert saved == ["whole"]
    assert {r.tool_call_id: r.status for r in results} == {"c1": "success", "c2": "error"}


@pytest.mark.asyncio
async def test_a_finished_call_runs():
    saved, _, results, _ = await _run({"stop_reason": "tool_use"}, [_call("c1", "whole")])
    assert saved == ["whole"]
    assert results[0].status == "success"
