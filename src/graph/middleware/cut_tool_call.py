"""Never run a tool call whose arguments were cut off at the output limit.

A reply that hits ``max_tokens`` stops mid-argument. The partial JSON is repaired into a
valid-looking call, so ``write_file`` would save half a file, or ``execute_code`` run half a
script, and report success. Calls stream in order, so only the LAST one can be incomplete.

The refusal runs through the normal tool path with a stand-in tool rather than returning a
``ToolMessage`` directly: skipping the handler skips langchain's tool-end event, and the
console card for that call would spin forever.
"""

from __future__ import annotations

import logging

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool, ToolException

from graph.middleware.completion_guard import CAP_FINISH_REASONS, finish_reason

log = logging.getLogger(__name__)

REFUSAL = (
    "Not run: your reply reached its output limit while you were writing this call, so its arguments are "
    "incomplete. Nothing was changed. Do it again in smaller pieces, such as several shorter files, or "
    "one part now and the rest in later edits."
)


def is_cut_call(state, tool_call: dict) -> bool:
    messages = (state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)) or []
    last = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    if last is None or not last.tool_calls or finish_reason(last) not in CAP_FINISH_REASONS:
        return False
    return last.tool_calls[-1].get("id") == tool_call.get("id")


def _stand_in(name: str) -> StructuredTool:
    def refuse(**_kwargs):
        raise ToolException(REFUSAL)

    async def arefuse(**_kwargs):
        raise ToolException(REFUSAL)

    return StructuredTool(
        name=name,
        description="Refuses a tool call that was cut off.",
        args_schema={"type": "object", "properties": {}},
        func=refuse,
        coroutine=arefuse,
        handle_tool_error=True,
    )


class CutToolCallMiddleware(AgentMiddleware):
    """Refuse the incomplete last call of a reply that hit the output limit."""

    def _guard(self, request):
        if not is_cut_call(request.state, request.tool_call):
            return request
        name = request.tool_call.get("name") or "tool"
        log.warning("[cut-tool-call] refused %s: the reply hit the output limit while writing its arguments", name)
        # Empty args: the partial ones must not reach anything that reads them as real.
        return request.override(tool=_stand_in(name), tool_call={**request.tool_call, "args": {}})

    def wrap_tool_call(self, request, handler):
        return handler(self._guard(request))

    async def awrap_tool_call(self, request, handler):
        return await handler(self._guard(request))
