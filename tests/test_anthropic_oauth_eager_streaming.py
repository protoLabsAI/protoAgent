"""The anthropic-oauth client turns on ``eager_input_streaming`` for every client tool.

Without the flag Anthropic holds a tool argument back until it is complete, so a long
``write_file`` was silent for its whole generation and the stall guard aborted a healthy call.
It also feeds the ADR 0118 D3 live artifact preview (#4120).
"""

from __future__ import annotations

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

import graph.providers.anthropic_oauth as ao


@tool
def show_artifact(code: str) -> str:
    """A write tool that streams its ``code`` argument."""
    return code


show_artifact.metadata = {"stream_args": "code"}


@tool
def get_weather(city: str) -> str:
    """A plain tool with no stream_args metadata."""
    return city


@pytest.fixture
def oauth_model():
    if ao._OAuthChatAnthropic is None:  # pragma: no cover — langchain-anthropic absent
        pytest.skip("langchain-anthropic not installed")
    return ao._OAuthChatAnthropic(
        model="claude-sonnet-5-5",
        oauth_token="cc-TEST",
        api_key="oauth-via-auth-token",
        max_tokens=64,
        max_retries=0,
    )


def _payload_tools(model) -> dict[str, dict]:
    """Bind one stream_args tool + one plain tool, build the request payload, index by name."""
    bound = model.bind_tools([show_artifact, get_weather])
    payload = model._get_request_payload([HumanMessage("hi")], **bound.kwargs)
    return {t["name"]: t for t in payload["tools"]}


def test_every_client_tool_streams_its_arguments(oauth_model):
    tools = _payload_tools(oauth_model)
    assert {name: t.get("eager_input_streaming") for name, t in tools.items()} == {
        "show_artifact": True,
        "get_weather": True,
    }


def test_anthropic_server_tools_are_left_alone(oauth_model):
    bound = oauth_model.bind_tools([get_weather, {"type": "web_search_20250305", "name": "web_search"}])
    payload = oauth_model._get_request_payload([HumanMessage("hi")], **bound.kwargs)
    flags = {t["name"]: "eager_input_streaming" in t for t in payload["tools"]}
    assert flags == {"get_weather": True, "web_search": False}
