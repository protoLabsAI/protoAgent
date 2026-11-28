"""No empty text block reaches Anthropic from the anthropic-oauth client.

A Claude 5 reply streamed with no tools bound (the closing call after ``request_decision``)
merges into ``["", {thinking}, "text"]``: langchain-anthropic coerces text deltas to strings
when the payload has no tools/thinking, while the model's always-on thinking still arrives
as a block. The ``""`` replays as ``{"type": "text", "text": ""}``, which Anthropic rejects
with ``messages: text content blocks must be non-empty`` — on every later call, so the
session silently runs on the fallback model for good. The client must scrub it.
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

import graph.providers.anthropic_oauth as ao


@pytest.fixture
def oauth_model():
    if ao._OAuthChatAnthropic is None:  # pragma: no cover — langchain-anthropic absent
        pytest.skip("langchain-anthropic not installed")
    return ao._OAuthChatAnthropic(
        model="claude-opus-5-5",
        oauth_token="cc-TEST",
        api_key="oauth-via-auth-token",
        max_tokens=64,
        max_retries=0,
    )


def _merged_post_ask_reply() -> AIMessage:
    """The exact shape the checkpoint holds: built the way streaming builds it."""
    merged = (
        AIMessageChunk(content="")
        + AIMessageChunk(content=[{"type": "thinking", "thinking": "", "signature": "sig", "index": 0}])
        + AIMessageChunk(content="Your decision is waiting above.")
    )
    assert merged.content[0] == ""  # guard: the repro still produces the poisoned shape
    return AIMessage(content=merged.content)


def _text_blocks(payload: dict) -> list[dict]:
    return [
        b
        for m in payload["messages"]
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "text"
    ]


def test_post_ask_reply_replays_without_an_empty_text_block(oauth_model):
    history = [HumanMessage("fix it"), _merged_post_ask_reply(), HumanMessage("Build it now")]
    payload = oauth_model._get_request_payload(history)
    texts = _text_blocks(payload)
    assert texts, "the real reply text must survive"
    assert all(b["text"].strip() for b in texts)
    assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
    assert [b["type"] for b in assistant["content"]] == ["thinking", "text"]


def test_message_with_only_empty_text_keeps_a_placeholder():
    payload = {"messages": [{"role": "assistant", "content": [{"type": "text", "text": "  "}]}]}
    out = ao.drop_empty_text_blocks(payload)
    assert out["messages"][0]["content"] == [{"type": "text", "text": "(no text)"}]
    assert payload["messages"][0]["content"] == [{"type": "text", "text": "  "}]  # input untouched


def test_clean_payload_is_returned_as_is():
    payload = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
    assert ao.drop_empty_text_blocks(payload) is payload
