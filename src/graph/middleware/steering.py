"""SteeringMiddleware (spike) — fold queued mid-turn user input into a running turn.

``before_model`` runs before every model call. Here it drains the per-session
steering queue (graph/steering.py) and, if the user injected anything while the
turn was working, appends it as HumanMessage(s) to the thread — so the model sees
the redirection on its very next step. Because it runs before the *next* model
call (i.e. right after a tool result comes back), the new input lands exactly at
the "next tool-call boundary" the user expects, without the stream being stopped.

No-op on a turn with an empty queue, so it never affects a normal turn. The queue
is keyed by the turn's ``session_id`` state channel (state_schema=ProtoAgentState).
"""

from __future__ import annotations

import logging

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage

from graph import steering
from graph.fence_scope import in_private_segment

logger = logging.getLogger(__name__)

# Frame the injected text so the model reads it as a mid-task interjection (it may
# redirect, or continue if it doesn't change the task) rather than a fresh request.
# The wording mirrors the convergent comp pattern — Claude Code's h2A queue and
# protoCLI's handleCompletedTools both wrap mid-turn input this way — validated in
# the steering due-diligence.
_INTERJECTION = (
    "[User message received while you were working — address it now if it changes the "
    "task, otherwise acknowledge briefly and keep going with your current work]\n\n"
)


def strip_interjection(text: str) -> str:
    """The operator's own text of a folded steer — ``text`` without the model-facing
    interjection frame (unchanged when it carries none)."""
    return text[len(_INTERJECTION) :] if text.startswith(_INTERJECTION) else text


class SteeringMiddleware(AgentMiddleware):
    """Inject queued mid-turn user messages before the next model call."""

    def before_model(self, state, runtime):  # type: ignore[override]
        update, queued = self._drain(state)
        if queued:
            # The SYNC path must announce the boundary too. It used to dispatch nothing,
            # so a turn taking this path folded the operator's message in and left every
            # consumer — the console's queued bubble included — with no signal that it had
            # been read. `steering.drained()` records it either way (below), but the live
            # marker is what places it at the right point in the reply.
            try:
                from langchain_core.callbacks import dispatch_custom_event

                dispatch_custom_event("steer_consumed", {"items": queued})
            except Exception:  # noqa: BLE001 — a UI marker must never fail the turn
                logger.debug("steer-consumed boundary was not dispatched (sync)", exc_info=True)
        return update

    async def abefore_model(self, state, runtime):  # type: ignore[override]
        update, queued = self._drain(state)
        if queued:
            # This event is the exact UI chronology boundary: everything already
            # streamed happened before the steer, and the next model call is the
            # first work that can reflect it. The A2A bridge forwards it as a typed
            # working frame; plain consumers safely ignore it.
            try:
                from langchain_core.callbacks import adispatch_custom_event

                await adispatch_custom_event("steer_consumed", {"items": queued})
            except Exception:  # noqa: BLE001 — a UI marker must never fail the turn
                # A graph invoked outside an event-stream callback context cannot
                # dispatch. The steer is still in `update`, `steering.drained()` still
                # records that the agent read it, and the console's turn-end queue
                # reconciliation remains the conservative placement fallback.
                logger.debug("steer-consumed boundary was not dispatched", exc_info=True)
        return update

    @staticmethod
    def _inject(state) -> dict | None:
        return SteeringMiddleware._drain(state)[0]

    @staticmethod
    def _drain(state) -> tuple[dict | None, list[dict]]:
        session_id = state.get("session_id") if isinstance(state, dict) else getattr(state, "session_id", None)
        if not session_id:
            return None, []
        # A durably-scheduled segment (ADR 0131 P1c) fixes its audience before its first
        # model call and stamps it here; the drain is then scoped to that audience so a model
        # call never folds in the other audience's queued inputs — they wait for their own
        # segment. No audience (every ordinary turn) drains the whole queue, exactly as before.
        audience = state.get("segment_audience") if isinstance(state, dict) else getattr(state, "segment_audience", None)
        if not audience and in_private_segment():
            # A live privately-steered turn (ADR 0131 P1h.3) is a private segment even though
            # nothing stamped its state: an ordinary steer that arrives while it runs is a
            # PEER input and must wait for its own turn (the turn-end restart starts it),
            # never fold into the private model call.
            audience = steering.AUDIENCE_PRIVATE
        queued = steering.drain(session_id, audience) if audience else steering.drain(session_id)
        if not queued:
            return None, []
        # One framed HumanMessage carrying all queued text. The add_messages reducer
        # appends it to the thread before the model node runs, so the very next model
        # call sees it. The console settles the user's ORIGINAL text into the thread
        # (per-id); only the model sees the framed interjection.
        combined = "\n\n".join(item["text"] + ("\n\n" + item["refs"] if item.get("refs") else "") for item in queued)
        content: str | list[dict] = _INTERJECTION + combined
        if any(item.get("images") for item in queued):
            from graph.image_limits import fit_data_uri

            content = [{"type": "text", "text": content}]
            for item in queued:
                if not item.get("vision"):
                    continue
                for _mime, uri in item.get("images", []):
                    fitted = fit_data_uri(uri)
                    if fitted is not None:
                        content.append({"type": "image_url", "image_url": {"url": fitted}})
                    else:
                        content.append(
                            {
                                "type": "text",
                                "text": "[an attached image was omitted: too large to send to the model]",
                            }
                        )
        from graph.compaction_engine import sent_at_kwargs

        # Stamped like a chat message, so a compaction's verbatim operator block can date it.
        # A fold into a private segment stays part of that private turn (never archived).
        stamps = sent_at_kwargs()
        stamps["steered"] = True  # Part of the running turn, even after checkpoint replay.
        if audience == steering.AUDIENCE_PRIVATE:
            from graph.conversation_audience import AUDIENCE_KWARG, PRIVATE_AUDIENCE

            stamps[AUDIENCE_KWARG] = PRIVATE_AUDIENCE
        update: dict = {"messages": [HumanMessage(content=content, additional_kwargs=stamps)]}
        # A message that arrived FENCED (#2972 — e.g. held behind a parked interrupt by
        # the HITL hold) carries its fence: the rest of the pass that reads it runs under
        # the intersection of every folded fence and the pass's own (narrowest wins), so
        # the untrusted text never reaches a wider toolset than the one it was sent with.
        fences = [item["fence"] for item in queued if item.get("fence")]
        if fences:
            from graph.middleware.subagent_fence import intersect_fences

            current = state.get("subagent_fence") if isinstance(state, dict) else getattr(state, "subagent_fence", None)
            for fence in fences:
                current = intersect_fences(current, fence)
            update["subagent_fence"] = current
        # The live boundary marker carries what the console reconciles (ids, text) — not
        # the fence or attachment data.
        return update, [{"id": item["id"], "text": item["text"]} for item in queued]
