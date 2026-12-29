"""Unified delegate registry — `delegate_to` over a2a / openai / acp (ADR 0025).

One tool, ``delegate_to(target, query)``, dispatches to any configured delegate:
a fleet **A2A agent**, an OpenAI-compatible **model endpoint**, or an **ACP coding
agent**. Replaces the three split surfaces (`peer_consult`, `code_with`, and the
gateway-only model) with one hot-swappable roster.

PR1 (this slice): the registry + `delegate_to` + the three adapters, configured
via the ``delegates`` config section and hot-reloaded by Save & Reload. The CRUD
REST API (PR2) and the React panel (PR3) build on this. Enabled by default — it
contributes ``delegate_to`` only once you declare a delegate in config (a no-op
until then), so the gate is the delegate, not a plugin toggle.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import os
from typing import Annotated, Any

from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command

from .adapters import DelegateError, mark_delegation_detached
from .registry import DelegateRegistry

log = logging.getLogger("protoagent.plugins.delegates")


# In-flight background-delegation dedup (protoAgent#4832). Maps a delegation's dedupe
# key -> the id of the background job that owns it. Liveness is NOT tracked here: it is
# read from the background-job store (the authoritative registry) in
# ``_live_background_job``, so this is an index, not a parallel liveness store. The key is
# freed when the job settles — promptly in ``_work``'s ``finally`` and lazily whenever the
# store reports the job non-running — so an identical re-send is refused only while the
# first run is actually running. The managed-git ``item_id`` claim is a separate, older
# dedup inside ``registry.dispatch`` and is left untouched.
_INFLIGHT_DELEGATIONS: dict[str, str] = {}

# How much longer an ADOPTED foreground ACP dispatch may keep running after its foreground
# wait budget elapses (#5318). Once the operator's timeout passes, the tool returns a
# collectable task id and the original run continues in the background for this long so its
# managed-git finalization and diff capture complete; collection waits on that same run.
_ADOPTED_ACP_CONTINUATION_S = 1800


def _background_dedupe_key(target: str, query: str) -> str:
    """Stable identity for a background delegation: the target plus a sha256 of the query
    with whitespace collapsed and letter case folded, so a re-send that differs only in
    spacing or case still hashes to the same key — that is exactly the duplicate that
    produced conflicting side effects in friction 4512aeca."""
    normalized = " ".join(str(query).split()).casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"{target}\x00{digest}"


def _live_background_job(mgr, key: str):
    """The still-``running`` background job that owns ``key``, read from the background-job
    store (the authoritative registry), or ``None``.

    A finished / failed / stopped / pruned / unknown job frees the key and returns
    ``None``. Falls OPEN (no dedup, key freed) when the manager exposes no store or the
    store can't be read — a send is never refused on a signal we cannot verify.
    """
    job_id = _INFLIGHT_DELEGATIONS.get(key)
    if not job_id:
        return None
    store = getattr(mgr, "store", None)
    if store is None:
        _INFLIGHT_DELEGATIONS.pop(key, None)
        return None
    try:
        job = store.get(job_id)
    except Exception:  # noqa: BLE001 — an unreadable store must never block a send
        _INFLIGHT_DELEGATIONS.pop(key, None)
        return None
    if job is None or getattr(job, "status", None) != "running":
        _INFLIGHT_DELEGATIONS.pop(key, None)
        return None
    return job


def _in_flight_delegation(mgr, session: str, target: str):
    """This chat's newest still-running background delegation to ``target``, or None (#5939).

    A second request to a peer still working on the first belongs in the SAME conversation:
    sent with ``join_task_id`` it queues behind that turn on the peer's thread (#5913) and is
    handled next, with the first one's history, instead of opening a parallel conversation
    that knows nothing of it. None when nothing is in flight or the store can't be read —
    the send then continues the chat's remembered conversation instead."""
    store = getattr(mgr, "store", None)
    if store is None or not session:
        return None
    try:
        jobs = store.list(origin_session=session, status="running", include_dismissed=True)
    except Exception:  # noqa: BLE001 — an unreadable store must never block a send
        return None
    for job in jobs:  # newest first
        if getattr(job, "subagent_type", "") == "delegate" and getattr(job, "result_author", "") == target:
            return job
    return None


# How long a background delegation waits for the earlier in-flight request it follows to be
# accepted by the peer, so it can join that request's conversation (#5939). Two requests sent
# in the same turn would otherwise both go out before the peer named a conversation for the
# first, and open two.
_JOIN_ACK_WAIT_S = 30.0


async def _peer_task_to_join(store, job_id: str, *, wait_s: float | None = None) -> str:
    """The peer task id of background job ``job_id`` once the peer has accepted it, while it is
    still running — or ``""`` when it settled first (its answer taught the chat's conversation
    already), never got accepted within ``wait_s``, or can't be read."""
    import asyncio
    import time

    deadline = time.monotonic() + (_JOIN_ACK_WAIT_S if wait_s is None else wait_s)
    while True:
        try:
            job = store.get(job_id)
        except Exception:  # noqa: BLE001 — unreadable: send on the remembered conversation
            return ""
        if job is None or getattr(job, "status", "") != "running":
            return ""
        if getattr(job, "peer_task_id", ""):
            return str(job.peer_task_id)
        if time.monotonic() >= deadline:
            return ""
        await asyncio.sleep(0.05)


def _release_inflight_delegation(key: str, job_id: str | None) -> None:
    """Free ``key`` once its job settles, but only if it still points at THIS job — a
    later, distinct job that reclaimed the key (same target + query) must not be cleared
    by the earlier job's teardown."""
    if job_id and _INFLIGHT_DELEGATIONS.get(key) == job_id:
        _INFLIGHT_DELEGATIONS.pop(key, None)


def _inflight_age_seconds(job) -> int | None:
    """How long the in-flight job has been running, from its ``created_at`` stamp, or
    ``None`` if it can't be read — the refusal then just omits the age."""
    created = getattr(job, "created_at", None)
    if not created:
        return None
    from datetime import UTC, datetime

    try:
        started = datetime.fromisoformat(str(created))
    except (TypeError, ValueError):
        return None
    try:
        return max(0, int((datetime.now(UTC) - started).total_seconds()))
    except (TypeError, ValueError):
        return None


def _duplicate_delegation_refusal(target: str, job) -> str:
    """The refusal returned for a background re-send that duplicates a still-running job.
    Names the running job id, its target and its age so the agent can find it, and points
    at ``force=true`` as the deliberate override."""
    job_id = getattr(job, "id", "") or "?"
    age = _inflight_age_seconds(job)
    age_str = f", running for {age}s" if age is not None else ""
    return (
        f"Refused: a background delegation to {target!r} with this same query is already "
        f"in flight (job `{job_id}`{age_str}). Re-sending it would run the work twice and "
        "duplicate its side effects (posts, queue writes, brand-kit/state updates). Don't "
        "re-delegate — the running job's reply comes back to you automatically on a later "
        "turn. If you truly need to send it again anyway, pass force=true."
    )


_AMENDMENT_CHAIN_MAX = 16


def _request_ref(job) -> str:
    """How an earlier delegation is named to the peer: its ids, when it was sent, how it
    stands on this side, and the opening of its REQUEST. ``job.prompt`` is the request the
    agent wrote, never an amendment preamble (``_spawn_background_delegation`` stores it
    apart from the text actually sent), so an amended amendment quotes real words."""
    from infra.text import first_sentence

    ids = ", ".join(x for x in (
        f"job {job.id}",
        f"your task {job.peer_task_id}" if job.peer_task_id else "",
        f"message {job.peer_message_id}" if job.peer_message_id else "",
    ) if x)
    if job.status == "running":
        where = "still in flight with you" if job.peer_task_id else "sent but not yet acknowledged (it may never have reached you)"
    elif job.status == "completed":
        where = "answered"
    else:
        cause = " ".join(str(job.error or job.result or "").split())[:240]
        where = f"ended {job.status} before you answered it" + (f" ({cause})" if cause else "")
    return f"{ids}, sent {job.created_at}, {where}; it began: \"{first_sentence(job.prompt)}\""


def _amendment_root(store, job):
    """The first request of an amendment chain ``job`` belongs to, or None when ``job`` is
    not itself an amendment. Follows ``amends`` links, bounded and cycle-safe; a link to a
    pruned row stops at the last job still on record."""
    seen = {job.id}
    root = None
    current = job
    for _ in range(_AMENDMENT_CHAIN_MAX):
        parent_id = getattr(current, "amends", "") or ""
        if not parent_id or parent_id in seen:
            break
        parent = store.get(parent_id)
        if parent is None:
            break
        seen.add(parent_id)
        root = current = parent
    return root


def _amendment_preamble(target: str, amends: str) -> tuple[str, str, str]:
    """``(error, preamble, peer task id)`` for ``delegate_to(amends=<job id>)`` (#5053).

    A peer that receives "fold this in" needs to know which request "this" is — the same
    conversation can hold several (#5939), and if the earlier request failed on its side it
    may hold no trace of it at all. The preamble names the earlier request the way
    the peer knows it (its task id and our message id, from the job row) plus how that
    request stands on this side, so the peer can match it or say plainly it never had it."""
    try:
        from runtime.state import STATE

        store = getattr(getattr(STATE, "background_mgr", None), "store", None)
    except Exception:  # noqa: BLE001 — no runtime state ⇒ nothing to resolve against
        store = None
    job = store.get(amends) if store is not None else None
    if job is None or job.subagent_type != "delegate":
        return (f"Error: `amends` names no background delegation {amends!r} — pass the `bg-…` "
                "job id the earlier delegate_to(background=True) returned.", "", "")
    if job.result_author and job.result_author != target:
        return (f"Error: job {amends!r} was sent to {job.result_author!r}, not {target!r}.", "", "")
    root = _amendment_root(store, job)
    preamble = f"[Amendment: this amends my earlier request to you ({_request_ref(job)}). "
    if root is not None:
        # A chain (#5053 follow-up): the parent is what this changes, but it was itself an
        # amendment — the brief the peer must find is the ROOT, so name both.
        preamble += f"That request was itself an amendment; the original brief was {_request_ref(root)}. "
    preamble += (
        "If you already acted on that request, reconcile what you did with this change rather "
        "than starting the work again. If you have no record of these requests, say so plainly "
        "rather than guessing.]\n\n"
    )
    # The peer task the amendment joins (#5913): the request it amends, which is where the
    # peer's conversation about this work lives. Empty when the peer never acknowledged it.
    return "", preamble, str(job.peer_task_id or "")


def _build_delegate_to(registry: DelegateRegistry):
    listing = registry.listing()

    @tool
    async def delegate_to(
        target: str,
        query: str,
        summary: str = "",
        background: bool = False,
        force: bool = False,
        item_id: str = "",
        resume_task_id: str = "",
        timeout: int = 0,
        project: str = "",
        fresh_session: bool | None = None,
        amends: str = "",
        state: Annotated[Any, InjectedState] = None,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str | Command:
        """Hand a question or task to one of your configured delegates and return its reply.

        Use this to reach beyond your own context: ask a fleet **agent**, consult
        another **model endpoint**, or hand a repo-scoped coding job to a **coding
        agent**. Pick the delegate whose description best fits the task.

        **Strongly prefer ``background=True``** for a goal-driven fan-out, for
        reaching multiple delegates, or for any delegation that may take more than a
        couple of seconds. Foreground (the default) is only for a single quick consult
        whose answer you need to finish the current reply. A background delegation runs
        detached: you get a job handle back immediately, and the delegate's reply is
        delivered to you automatically on a later turn (you don't hold your turn open
        waiting). In-flight background jobs are tracked in the background panel
        (``GET /api/background``).

        **After you start a background delegation, END YOUR TURN.** Do NOT try to wait
        or poll for it, and do NOT re-delegate the same work — each delegate's reply
        comes back to you automatically on a later turn; synthesize once the replies
        arrive. **When you fan out to several delegates, wait until you have received
        ALL of their replies before you synthesize — don't synthesize on the first one
        back.**

        Args:
            target: the delegate name (see the available list in this tool's
                description).
            query: the full, self-contained question or instruction — the delegate
                does not see this conversation, so restate what it needs.
            summary: ONE short line saying what you're asking, written for your
                operator (e.g. "Review PR #13 and merge it"). The chat shows this
                instead of the full query, which stays one click away. Always set it.
            background: run the delegation detached and get the reply back on
                completion, instead of waiting inline (default False).
            force: send a delegation even when an identical background job (same target,
                same query) is still running (default False). A background or ACP re-send is
                refused by default so a delegate's side effects can't be applied twice;
                set this only when you deliberately want a second concurrent run.
            fresh_session: ACP session policy for this dispatch. Defaults to fresh for
                background jobs and reuse for foreground calls. False continues the
                current conversation. Explicit task resumes always keep their task.
            item_id: stable work-item id for a coding task on a managed-git coding
                agent — one PR per id, and a second dispatch of an in-flight id is
                refused instead of duplicating the work. Use the issue/board id when
                there is one; leave empty to derive one from the query text.
            resume_task_id: answer a PARKED delegation. When a delegate replies
                "⏸ … needs input" with a parked task id, it stopped mid-task to ask
                a question — call this tool again with the SAME target, the ANSWER
                as `query`, and that task id here: the delegate resumes exactly
                where it parked. If you can't answer the question yourself, get the
                answer first (ask your own operator with ask_human if you have it —
                your question bubbles up the chain the same way), THEN resume.
                Never re-delegate the original task instead of resuming — that
                starts the work over. The same id also COLLECTS a delegation that
                timed out while the peer was still working: when a reply says the
                delegate is "still running … on task <id>", call this tool with the
                same target, any short `query` (e.g. "collect the result") and that
                id — it waits on the SAME task (re-sending nothing) and returns the
                peer's answer once it lands.
            timeout: max seconds to wait for the delegate's reply before failing,
                overriding the delegate's configured timeout for THIS call only.
                Leave 0 (the default) to use the configured timeout. Raise it for a
                known-long job — a coding agent running a full TDD cycle, venv
                setup, or a CI gate — that would otherwise exceed the delegate's
                default (ACP coding delegates default to 1800s / 30 min). Foreground
                ACP calls return a collectable task on timeout; the original dispatch
                has up to 30 additional minutes to finish. Collection sends no new prompt.
            project: coding agents only — the name of a registered project (as
                `list_projects` shows it) to run THIS call in, instead of the coding
                agent's configured directory. Use it to hand a focused fix in a specific
                project to a coder. The project must be read-write (not no-delete). For a
                git project the reply ends with what the coder changed (a diff stat plus
                the diff), so you can check the work instead of trusting the coder's
                summary. Leave empty to use the delegate's own directory. Sent to any
                other delegate, the project is named in the ask instead.
            amends: the `bg-…` job id of an earlier background delegation to the SAME
                target that this one corrects or extends. The delegate is told which of
                its tasks this amends and how that request stands (still running, failed,
                answered), so it can fold the change in — or tell you it never got the
                original. On an agent delegate the amendment is sent into the SAME
                conversation as that request: if the delegate is still working on it, the
                amendment waits for that turn to finish and is handled next, with its
                history, rather than running alongside it. On a coding delegate the
                amendment waits until that job finishes, then runs as a new job told how
                the earlier one ended. Use this — never a second plain
                delegation — to correct work that is still in flight. Leave empty for a new
                request.
        """
        if not str(query).strip() and not (
            str(resume_task_id or "").strip() and registry.get(target) is not None
            and registry.get(target).type == "acp"
        ):
            return "Error: `query` is empty — give the delegate something to do."
        # Normalize identity ONCE at the tool boundary: whitespace-padded ids must not
        # hash/claim differently from their trimmed twin (that would silently defeat
        # the one-PR-per-item dedup).
        item_id = str(item_id or "").strip()
        resume_task_id = str(resume_task_id or "").strip()
        amends = str(amends or "").strip()
        # The request the agent wrote, kept apart from any amendment preamble: it is what the
        # job records and titles, so a later amendment quotes real words (#5053 follow-up).
        request = str(query)
        join_task_id = ""
        if amends:
            error, preamble, join_task_id = _amendment_preamble(target, amends)
            if error:
                return error
            query = preamble + request
        # 0 (or anything ≤ 0) ⇒ use the delegate's configured timeout; a positive value
        # is a per-call override (seconds) threaded down to the adapter's dispatch.
        try:
            timeout_s: float | None = float(timeout) if timeout and float(timeout) > 0 else None
        except (TypeError, ValueError):
            timeout_s = None
        scope = None
        project = str(project or "").strip()
        if project:
            d = registry.get(target)
            if d is None:
                return f"Error: unknown delegate {target!r}. Available: {registry.listing() or '(none)'}."
            if d.type != "acp":
                # Only a coder's workdir can be scoped. Any other delegate runs its own
                # tools, so the project travels as words in the ask rather than failing a
                # call the model will just retry without it.
                from .projects import describe_for_peer

                query = f"{query}\n\n{describe_for_peer(project)}"
            else:
                from .projects import resolve

                try:
                    scope = resolve(project)
                except DelegateError as exc:
                    return f"Error: {exc}"
        d = registry.get(target)
        if d is not None and d.type == "acp" and (not background or resume_task_id):
            try:
                return await _foreground_acp(
                    registry, target, query, state, timeout=timeout_s, item_id=item_id,
                    resume_task_id=resume_task_id, project=scope, fresh_session=bool(fresh_session),
                    summary=summary, tool_call_id=tool_call_id,
                    force=force,
                )
            except Exception as exc:  # noqa: BLE001 — failed collection must not trigger a resend
                return f"Error: ACP task could not be read: {exc}. The delegate may still apply side effects."
        if background:
            return await _spawn_background_delegation(
                registry,
                target,
                query,
                state,
                item_id=item_id,
                resume_task_id=resume_task_id,
                timeout=timeout_s,
                summary=summary,
                project=scope,
                fresh_session=fresh_session,
                force=force,
                amends=amends,
                request=request,
                join_task_id=join_task_id,
            )
        from graph.delegate_progress import progress_sink

        from . import conversations

        try:
            # A coding delegate reports its live progress into this delegation's ask row
            # (#3979) — a LangChain custom event under THIS tool's run, which the turn
            # stream keys to the row by run id. Foreground only: the background branch
            # above returned already, and reports through its job instead.
            # The ask summary → a2a thread title (#5283) rides a ContextVar read by
            # `registry.dispatch`, like the origin session and project scope, so it reaches
            # the send path through host-free `graph/mention_op` too.
            with progress_sink(_tool_progress_sink()), conversations.delegate_summary(summary):
                return await _dispatch_into_room(
                    registry,
                    target,
                    query,
                    state,
                    tool_call_id=tool_call_id,
                    item_id=item_id or None,
                    resume_task_id=resume_task_id or None,
                    timeout=timeout_s,
                    project=scope,
                    fresh_session=bool(fresh_session),
                    join_task_id=join_task_id,
                )
        except DelegateError as exc:
            # A stopped member of THIS box's fleet is recoverable: ask, start, retry.
            # Anything else — a remote peer, a timeout, an HTTP error, an operatorless
            # instance — falls through to the error, unchanged.
            retried = await _offer_start_and_retry(
                registry,
                target,
                query,
                state,
                exc,
                tool_call_id=tool_call_id,
                item_id=item_id or None,
                resume_task_id=resume_task_id or None,
                timeout=timeout_s,
            )
            if retried is not None:
                return retried
            return f"Error: {exc}"
        except Exception as exc:  # noqa: BLE001 — surface as a tool error string
            log.warning("[delegates] dispatch to %r failed: %s", target, exc)
            return f"Error: delegate {target!r} failed: {type(exc).__name__}: {exc}"

    delegate_to.description = f"{delegate_to.description}\n\nAvailable delegates: {listing or '(none configured)'}."
    return delegate_to


async def _foreground_acp(
    registry, target, query, state, *, timeout, item_id, resume_task_id, project, fresh_session, summary, tool_call_id,
    force=False,
):
    """Keep the original ACP dispatch collectable after the foreground wait (#5318)."""
    from infra import clock
    from runtime.state import STATE
    from tools.session import _session_id_from

    from . import conversations

    mgr = getattr(STATE, "background_mgr", None)
    session = _session_id_from(state) or ""
    budget = timeout or getattr(registry.get(target), "timeout_s", 1800)

    def running(job_id):
        return (
            f"delegate {target!r} still running after {budget:g}s on task {job_id}. "
            f"Collect the same run with delegate_to(target={target!r}, query='', "
            f"resume_task_id={job_id!r}); do not re-send the work."
        )

    def terminal(job):
        return job.result if job.status == "completed" else f"Error: {job.status}: {job.result}"

    if resume_task_id:
        job = mgr.store.get(resume_task_id) if mgr is not None else None
        if (job is None or job.subagent_type != "delegate" or job.result_author != target
                or job.origin_session != session):
            return "Error: no collectable ACP task for this delegate and session. Do not re-send blindly."
        # Already settled (cancel() marks the row synchronously, a restart reconciles it,
        # a normal finish flips it) → return the terminal result without waiting. Waiting on
        # an already-canceled task's live handle raced its unwind on the Windows proactor
        # loop and timed the tiny collection budget out, falsely reporting "still running".
        if job.status != "running":
            return terminal(job)
        try:
            tracked = await mgr.wait_work(resume_task_id, budget)
        except asyncio.TimeoutError:
            return running(resume_task_id)
        job = mgr.store.get(resume_task_id)
        if job is None:
            return "Error: the tracked ACP task is no longer available; the delegate may have applied side effects."
        if job.status == "running":
            if not tracked:
                return (
                    "Error: the ACP task has no live collector (the host may have restarted). "
                    "The delegate may still apply side effects; inspect the work before retrying."
                )
            return running(resume_task_id)
        return terminal(job)

    # Adopted foreground work shares the background index. Check the authoritative
    # store before sending again, preserving the managed-git claim and force bypasses.
    if not item_id and not force:
        live = _live_background_job(mgr, _background_dedupe_key(target, query))
        if live is not None:
            return _duplicate_delegation_refusal(target, live)

    async def dispatch():
        from graph.delegate_progress import progress_sink

        with progress_sink(_tool_progress_sink()), conversations.delegate_summary(summary):
            # Preserve the whole dispatch, including managed-git finalization and diff
            # capture, with a bounded continuation window after the foreground budget.
            return await _dispatch_into_room(
                registry, target, query, state, tool_call_id=tool_call_id,
                timeout=budget + _ADOPTED_ACP_CONTINUATION_S, item_id=item_id or None,
                project=project, fresh_session=fresh_session,
            )

    async def record_room(messages):
        # The originating turn may still own this thread. Serialize the late write
        # with turns, but do not make collection wait for it: a resume tool can itself
        # be running under that same lock. Never replay the old ToolMessage.
        from graph.thread_ids import resolve_thread_id
        from langgraph.graph import START
        from server.turn_control import _thread_lock

        thread_id = resolve_thread_id(None, session)
        try:
            async with _thread_lock(thread_id):
                if STATE.graph is not None:
                    await STATE.graph.aupdate_state(
                        {"configurable": {"thread_id": thread_id}},
                        {"messages": messages}, as_node=START,
                    )
        except Exception:  # noqa: BLE001 — bookkeeping must not cost the collected reply
            log.exception("[delegates] recording adopted ACP exchange failed")

    def result_text(reply):
        if isinstance(reply, Command):
            from graph.mention_op import _room_meta

            written = reply.update["messages"]
            message = written[0]
            # Record ONLY the lead's question half of the room exchange. The delegate's own
            # reply (the `from=<target>` envelope) is written from this job's result by the
            # chat drain, because adoption sets result_author=target — recording it here too
            # would put the coder's answer in the transcript twice (#5318). The ToolMessage
            # at [0] is never replayed: it is a terminator for the finished foreground turn.
            envelopes = [m for m in written[1:] if _room_meta(m).get("from") != target]
            if envelopes:
                write = asyncio.create_task(record_room(envelopes))
                mgr._fire_tasks.add(write)
                write.add_done_callback(mgr._fire_tasks.discard)
            if message.status == "error":
                raise DelegateError(str(message.content))
            return str(message.content)
        return str(reply)

    task = asyncio.create_task(dispatch())
    adopted = False
    try:
        await clock.wait_for(asyncio.shield(task), budget)
        return task.result()
    except asyncio.TimeoutError:
        try:
            if mgr is None:
                raise RuntimeError("background manager unavailable")
            job_id = await mgr.adopt_work(
                task=task, result_text=result_text,
                origin_session=session, kind="delegate", result_author=target,
                description=f"delegate → {target}: {summary or query[:120]}", detail=query,
                origin_incognito=bool((state or {}).get("incognito")),
            )
            adopted = True
            dedupe_key = _background_dedupe_key(target, query)
            _INFLIGHT_DELEGATIONS[dedupe_key] = job_id
            task.add_done_callback(lambda _: _release_inflight_delegation(dedupe_key, job_id))
            return running(job_id)
        except Exception as exc:  # noqa: BLE001 — never promise an unstored handle
            log.exception("[delegates] could not adopt ACP dispatch")
            return (
                f"Error: ACP session could not be kept as a collectable task ({exc}). "
                "The local dispatch is being stopped, but the delegate may still apply side effects "
                "or have already applied them. Inspect the work before retrying."
            )
    except Exception as exc:  # noqa: BLE001 — match the tool's error surface
        return f"Error: {exc}"
    finally:
        if not adopted and not task.done():
            task.cancel()
        if not adopted:
            await asyncio.gather(task, return_exceptions=True)


def _tool_progress_sink():
    """A ``graph.delegate_progress`` sink that re-emits each snapshot as a
    ``delegate_progress`` custom event under the CALLING tool's run, or None outside one.

    The run config is captured NOW, in the tool body: the snapshots are produced on the
    ACP client's reader task, whose context holds no LangChain run, so a bare
    ``adispatch_custom_event`` there would have no parent run to attach to."""
    try:
        from langchain_core.callbacks import adispatch_custom_event
        from langchain_core.runnables.config import ensure_config

        config = ensure_config()
    except Exception:  # noqa: BLE001 — no run context (a unit test, a CLI call): no live view
        return None
    if not config.get("callbacks"):
        return None

    async def _sink(snapshot: dict) -> None:
        await adispatch_custom_event("delegate_progress", snapshot, config=config)

    return _sink


async def _offer_start_and_retry(
    registry: DelegateRegistry,
    target: str,
    query: str,
    state: Any,
    exc: DelegateError,
    *,
    tool_call_id: str,
    item_id: str | None,
    resume_task_id: str | None,
    timeout: float | None,
):
    """Ask to start a stopped local delegate, then retry once. ``None`` = not our case.

    Returning ``None`` rather than raising keeps every non-recoverable failure on
    exactly the path it had before: the caller reports the original error.
    """
    from .adapters import KIND_UNREACHABLE
    from .autostart import (
        attempt_allowed,
        consent_form,
        grant,
        granted,
        read_choice,
        start_and_wait,
        startable_member,
    )

    if getattr(exc, "kind", "") != KIND_UNREACHABLE:
        return None
    delegate = registry.get(target) if hasattr(registry, "get") else None
    url = getattr(delegate, "url", "") or ""
    member = startable_member(url)
    if member is None:
        return None
    if not attempt_allowed(member["id"]):
        # Already started once in this window and still unreachable — a member that
        # cannot come up must degrade to the plain error, not re-prompt every call.
        return None

    from tools.session import _session_id_from

    session_id = _session_id_from(state) or ""
    if not granted(session_id):
        if not _can_ask_operator():
            # On a headless instance nobody can answer, and a pending interrupt()
            # checkpoints the turn forever with every later message queued behind it
            # (the same reason run_command's approval defaults off there).
            return None
        from langgraph.types import interrupt

        choice = read_choice(interrupt(consent_form(member, coordinating=_is_coordinating(state))))
        if choice == "no":
            return (
                f"Error: {exc}\n\n{member['name']} was not started — the operator declined. "
                "Do not retry; ask how to proceed."
            )
        if choice == "session":
            grant(session_id)

    ready, detail = await asyncio.to_thread(start_and_wait, member)
    if not ready:
        return f"Error: could not start {member['name']}: {detail}"
    log.info("[delegates] started %s on demand; retrying the delegation", member["name"])
    # This runs INSIDE the caller's `except DelegateError`, so a failure here escapes
    # that handler entirely and reaches the model as an unhandled exception instead of
    # a tool-error string. A member that came up but still cannot serve the delegation
    # is an ordinary failure and has to read like one.
    try:
        return await _dispatch_into_room(
            registry,
            target,
            query,
            state,
            tool_call_id=tool_call_id,
            item_id=item_id,
            resume_task_id=resume_task_id,
            timeout=timeout,
        )
    except DelegateError as retry_exc:
        return f"Error: {retry_exc} (after starting {member['name']})"
    except Exception as retry_exc:  # noqa: BLE001 — same contract as the caller's guard
        log.warning("[delegates] retry after starting %s failed: %s", member["name"], retry_exc)
        return f"Error: delegate {target!r} failed after starting it: {type(retry_exc).__name__}: {retry_exc}"


def _can_ask_operator() -> bool:
    """Is there a human on this instance to answer an interrupt?"""
    return os.environ.get("PROTOAGENT_UI", "").strip().lower() != "none"


def _is_coordinating(state: Any) -> bool:
    """Whether this turn already involved another participant — wording only.

    Read off the room envelopes the delegation path writes (#3042/#3102): if the
    transcript already carries one, the lead is relaying between participants rather
    than making a single call.
    """
    try:
        messages = list((state or {}).get("messages") or []) if isinstance(state, dict) else []
    except Exception:  # noqa: BLE001 — wording must never break a dispatch
        return False
    return any((getattr(m, "additional_kwargs", {}) or {}).get("room") for m in messages)


def _outside_projects(delegate, project) -> bool:
    """Only ACP has a known local working directory. A call scope overrides its default."""
    from pathlib import Path

    from runtime.state import STATE
    from tools.fs_tools import live_project_registry

    from .projects import current_scope

    if delegate.type != "acp":
        return False
    scope = project if project is not None else current_scope()
    raw = scope.root if scope is not None else getattr(delegate, "workdir", "")
    if not raw or not Path(raw).expanduser().is_absolute():
        return False
    directory = Path(raw).expanduser().resolve(strict=True)
    fence = live_project_registry(getattr(STATE, "graph_config", None))
    if not directory.is_dir() or not fence.names() or fence.missing():
        return False
    for name in fence.names():
        root = fence.get(name).root.resolve(strict=True)
        if directory.is_relative_to(root) or root.is_relative_to(directory):
            return False
    return True


def _note_delegation(registry, target, state, project) -> None:
    """Flag actual sends and accepted background jobs, including turns with no file tools."""
    try:
        from tools.turn_undo import note_unrecorded

        delegate = registry.get(target)
        if delegate is None:
            return
        try:
            if _outside_projects(delegate, project):
                return
        except Exception:
            log.debug("[delegates] could not verify working directory", exc_info=True)
        note_unrecorded(state, "delegate_to", getattr(project, "name", ""))
    except Exception:  # A host without the journal must still be able to dispatch.
        log.warning("[delegates] could not note delegation for undo", exc_info=True)


async def _dispatch_into_room(
    registry: DelegateRegistry,
    target: str,
    query: str,
    state: Any,
    *,
    tool_call_id: str,
    item_id: str | None = None,
    resume_task_id: str | None = None,
    timeout: float | None = None,
    project=None,
    fresh_session: bool = False,
    join_task_id: str = "",
) -> str | Command:
    """Dispatch a foreground delegation and atomically add it to the room (#3102).

    A tool body runs while its graph turn owns the thread. Calling ``aupdate_state``
    here would race that turn's next checkpoint and lose the room record. Returning a
    ``Command`` lets the ToolNode reduce the address, reply, and required ToolMessage
    as part of the turn that produced them.

    Because this is the room helper, the delegation also gets the room's CONTINUITY:
    ``dispatch_into_room`` hands a conversational delegate this thread id as its
    ``conversation_key`` — a persistent ACP session for a coding agent, and since #3360
    the A2A ``contextId`` for an ``a2a`` peer. So two ``delegate_to`` calls to one peer in
    one session are two turns of ONE conversation on its side, and they share that
    conversation with the operator's ``@`` addresses to the same peer, which is what
    "a delegation IS a room address" means. Every path that falls back to ``plain()`` — a
    managed-git ``item_id`` claim, a parked-task resume, a turn with no session, a room
    write that failed — dispatch with no key and therefore open a conversation of their own.
    ``background=True`` never reaches here, but keys its own a2a sends to the same thread
    (``_spawn_background_delegation``, #5939), so it continues this conversation too.
    """
    _note_delegation(registry, target, state, project)

    async def plain() -> str:
        extra = {"fresh_session": True} if fresh_session and not resume_task_id else {}
        if join_task_id:
            extra["join_task_id"] = join_task_id
        if project is not None:
            return await registry.dispatch(
                target, query, item_id=item_id, resume_task_id=resume_task_id, timeout=timeout, project=project, **extra
            )
        return await registry.dispatch(
            target, query, item_id=item_id, resume_task_id=resume_task_id, timeout=timeout, **extra
        )

    # These identities have dispatch semantics the room helper deliberately does not
    # own. Preserve the managed-git claim and parked-task continuation exactly.
    # An amendment joins the conversation of the task it amends (#5913), not the room's —
    # but only when there IS one to join. A failed, parked or lost original leaves the
    # amendment an ordinary address, with the room's recording, continuity and late
    # collection.
    if join_task_id and not await registry.joinable(target, join_task_id):
        join_task_id = ""
    if item_id or resume_task_id or fresh_session or join_task_id:
        return await plain()
    try:
        from graph.mention_op import catchup_caps, dispatch_into_room
        from graph.thread_ids import resolve_thread_id
        from runtime.state import STATE
        from tools.session import _session_id_from

        from . import conversations

        session_id = _session_id_from(state) or ""
        if not session_id:
            return await plain()
        thread_id = resolve_thread_id(None, session_id)
        messages = list((state or {}).get("messages") or []) if isinstance(state, dict) else []
        # Bind the originating chat session so an answered a2a exchange records it beside the
        # resolved conversation key (#3362). `dispatch_into_room` reaches `registry.dispatch`
        # through host-free `graph/mention_op`, which can't carry a new argument, so the
        # session rides a ContextVar the registry reads. Same session that scopes a later
        # session-DELETE cleanup — the `@` path binds it identically in `server.chat_rooms`.
        from .projects import project_scope

        # The project scope rides a ContextVar across host-free `graph/mention_op` for the
        # same reason the origin session does (see `projects`).
        with conversations.origin_session(session_id), project_scope(project):
            outcome = await dispatch_into_room(
                registry,
                target,
                query,
                messages,
                thread_id=thread_id,
                speaker="assistant",
                timeout=timeout,
                # The room's catch-up bounds are the operator's (room.catchup_max_*), not this
                # call site's — one delegation and one `@` must see the same window.
                **catchup_caps(getattr(STATE, "graph_config", None)),
            )
    except Exception:  # noqa: BLE001 — conversation bookkeeping must never cost the reply
        log.exception("[delegates] recording delegation in the room failed")
        return await plain()

    if outcome["ok"]:
        result = outcome["reply"]
    else:
        from .base import KIND_STILL_RUNNING

        still_running = outcome.get("error_kind") == KIND_STILL_RUNNING
        if still_running:
            # Not a failure: the peer took the work and is still on it. The adapter's message
            # already names the task id, last state/status and the exact collect call
            # (#3700/#3775) — "failed" in front of it would read as "the work is lost".
            result = f"Error: {outcome['error']}"
        else:
            result = f"Error: delegate {target!r} failed: {outcome['error'] or 'unknown error'}"
        # The same late collection the `@` room gets (#3360b): a peer that was still working
        # when this gave up keeps its task, and its answer comes back to this session on a
        # later turn instead of being lost. Said to the lead so it neither re-delegates the
        # work (a duplicate task) nor tells the operator the answer is gone.
        incognito = bool(state.get("incognito")) if isinstance(state, dict) else False
        collecting = registry.collect_late(thread_id, target, session_id=session_id, incognito=incognito)
        if collecting and not still_running:
            result += (
                "\n\nIt may still be working — its answer will be delivered to you automatically on "
                "a later turn if it finishes. Do not re-delegate this."
            )
        elif still_running and not collecting and "delivered automatically" in result:
            # The message promised a collection the room could not start after all — say so
            # rather than leave the lead waiting on a delivery that never comes.
            result += (
                "\n\n(Automatic delivery could not be started — collect it yourself with the "
                "resume_task_id call above.)"
            )
    # A Command update needs the matching ToolMessage: ToolNode validates that every
    # model tool call has exactly one terminator. It also leaves the usual result in the
    # current loop, so the lead can synthesize immediately while the envelopes persist.
    # The ToolMessage goes FIRST: Anthropic requires a tool call's result to be the very
    # next message, and envelopes written ahead of it 400'd every later turn of the chat
    # ("tool_use ids were found without tool_result blocks immediately after").
    return Command(
        update={
            "messages": [
                ToolMessage(content=result, tool_call_id=tool_call_id, status="success" if outcome["ok"] else "error"),
                *outcome["messages"],
            ]
        }
    )


# How often an ACP amendment re-reads the job it is waiting on, and how long it waits at
# most. The cap is a backstop for a job row that never settles: past it the amendment runs
# anyway (as it always did) rather than never.
_AMENDMENT_WAIT_POLL_S = 2.0
_AMENDMENT_WAIT_MAX_S = 4 * 3600.0


async def _job_settled(store, job_id: str) -> None:
    """Wait until background job ``job_id`` is no longer running (or no longer on record)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _AMENDMENT_WAIT_MAX_S
    while loop.time() < deadline:
        job = store.get(job_id)
        if job is None or job.status in ("completed", "failed", "canceled"):
            return
        await asyncio.sleep(_AMENDMENT_WAIT_POLL_S)
    log.warning("[delegates] amendment stopped waiting on %s after %ss — sending it now", job_id, _AMENDMENT_WAIT_MAX_S)


async def _spawn_background_delegation(
    registry: DelegateRegistry,
    target: str,
    query: str,
    state: Any,
    *,
    item_id: str = "",
    resume_task_id: str = "",
    timeout: float | None = None,
    summary: str = "",
    project=None,
    fresh_session: bool | None = None,
    force: bool = False,
    amends: str = "",
    request: str = "",
    join_task_id: str = "",
) -> str:
    """Run a delegation as a detached background job (ADR 0050): return a handle now and
    drain the delegate's reply back into the spawning session on completion — the same
    durable store + concurrency cap + drain-on-next-turn notification that
    ``task(run_in_background=True)`` uses, so a slow delegate (a coding agent building a
    PR) never holds the caller's turn open.

    Refuses an in-flight DUPLICATE (protoAgent#4832): a second background delegation with
    the same target and the same (whitespace-/case-normalised) query, while the first is
    still running, is refused rather than run twice — two concurrent runs of the same ask
    apply conflicting side effects. ``force=True`` overrides it; a managed-git ``item_id``
    job keeps its own older claim-based dedup (``registry.dispatch``) and is not touched
    here; a resume (``resume_task_id``) is a continuation, not a new send, so it is exempt.

    Degrades gracefully: an unknown target fails fast (no orphan job), and if no
    ``BackgroundManager`` is wired (a lean/CLI/test context) it falls back to a plain
    inline dispatch so ``background=True`` is never worse than the synchronous path.
    """
    if registry.get(target) is None:
        return f"Error: unknown delegate {target!r}. Available: {registry.listing() or '(none)'}."

    try:
        from runtime.state import STATE

        mgr = getattr(STATE, "background_mgr", None)
    except Exception:  # noqa: BLE001 — no runtime state (e.g. a unit test) → inline
        mgr = None
    extra = {"project": project} if project is not None else {}
    if join_task_id:
        # An amendment goes into the conversation of the request it amends (#5913), so the
        # peer queues it behind that turn instead of running both at once on the same work.
        extra["join_task_id"] = join_task_id
    # Only ACP consumes this policy; explicit task resumes retain their identity.
    if registry.get(target).type == "acp" and not resume_task_id:
        extra["fresh_session"] = True if fresh_session is None else fresh_session
    # The ask summary → a2a thread title (#5283) rides a ContextVar read by
    # `registry.dispatch`, the same seam the origin session and project scope use.
    from . import conversations

    if mgr is None:
        _note_delegation(registry, target, state, project)
        with conversations.delegate_summary(summary):
            return await registry.dispatch(
                target, query, item_id=item_id or None, resume_task_id=resume_task_id or None, timeout=timeout, **extra
            )

    # In-flight duplicate guard (protoAgent#4832). A managed-git coding job keeps its own
    # claim-based dedup in ``registry.dispatch`` (so ``item_id`` is exempt here), and a
    # resume is a continuation rather than a fresh send — both bypass this. Everything else
    # gets one key per (target, normalised query); while a job holding that key is still
    # running we refuse the re-send unless ``force`` says otherwise.
    dedupe_key: str | None = None
    if not resume_task_id and not item_id:
        dedupe_key = _background_dedupe_key(target, query)
        if not force:
            live = _live_background_job(mgr, dedupe_key)
            if live is not None:
                return _duplicate_delegation_refusal(target, live)

    try:
        from tools.session import _session_id_from

        # Injected graph state, not the tracing contextvar (empty in a tool body) — the
        # session id is what the completion drains back to (ADR 0050).
        session = _session_id_from(state) or ""
    except Exception:  # noqa: BLE001 — best-effort; job still runs, drain is degraded
        session = ""

    # One conversation per (chat, peer), like a foreground delegation (#5939). Background
    # sends used to open a NEW peer conversation every time, so each request reached a peer
    # that remembered none of the earlier ones. An a2a peer now gets the chat's thread id as
    # its conversation key — the send continues the conversation the peer already has with
    # this chat — and, while an earlier background request to it is still running, joins
    # that request's task so the peer queues this one behind it on the same thread (#5913).
    # ACP keeps its own fresh-session policy above; a managed-git ``item_id`` claim and a
    # parked-task resume keep their own identities.
    # ``fresh_session=True`` asks for a new conversation, so it keeps the old fresh send, as
    # the foreground path does. The earlier in-flight request is picked HERE, at spawn, so a
    # job only ever follows requests sent before it; whether there is a peer task to join is
    # decided when the job runs (``_work``), after the peer has had a moment to accept it.
    # A coding (ACP) delegate has no peer conversation to queue on: every background job
    # gets its own session in the SAME working tree, so an amendment sent while the job it
    # amends is still running used to start a second coder beside the first, both editing
    # one checkout (jobCoach 2026-12-17: three opus coders in joshmabry-portfolio). Hold
    # the amendment until the amended job settles, then send it with a preamble that says
    # how that job ended. A chain (C amends B amends A) waits link by link.
    waits_for = amends if amends and registry.get(target).type == "acp" else ""
    follows = None
    if registry.get(target).type == "a2a" and session and not item_id and not resume_task_id and not fresh_session:
        from graph.thread_ids import resolve_thread_id

        extra["conversation_key"] = resolve_thread_id(None, session)
        extra["origin_session_id"] = session
        if not join_task_id:
            follows = _in_flight_delegation(mgr, session, target)

    # Filled with this job's id right after spawn so ``_work``'s teardown frees exactly the
    # key THIS job claimed (and never one a later same-key job reclaimed).
    inflight_owner: dict[str, str] = {}

    async def _work() -> str:
        # This coroutine runs in a COPY of the tool body's context (asyncio.create_task),
        # LangChain run context and all — so without saying otherwise it could still
        # dispatch a peer's cost row into the spawning turn's stream, but only when the
        # peer happens to answer before that turn closes (#3016). Detached work is not
        # the spawning turn's spend; mark it so the billing is skipped either way rather
        # than decided by the peer's latency.
        mark_delegation_detached()
        nonlocal query
        try:
            if waits_for:
                # The wait ran in ``before`` (outside the concurrency cap). Re-read how the
                # amended job stands now that it has ended, so the coder is told "answered"
                # or "failed", not the "in flight" seen at spawn. A row pruned meanwhile
                # can't be described, so the coder gets the request with a plain note.
                error, preamble, _ = _amendment_preamble(target, waits_for)
                query = (preamble if not error else (
                    f"[Amendment: this amends my earlier request to you (job {waits_for}), which has "
                    "finished. Reconcile what you did with this change rather than starting the work "
                    "again.]\n\n"
                )) + (request or query)
            if follows is not None:
                joined = await _peer_task_to_join(mgr.store, follows.id)
                if joined:
                    extra["join_task_id"] = joined
            # item_id rides into the dispatch itself, so the managed-git claim/dedup
            # applies identically to background and foreground fan-out (one registry,
            # one event loop). timeout rides down the same way so a per-call override
            # holds for a detached long-running coding job too. The resolved project scope is
            # captured HERE, at spawn — the job runs in the project it was started for even if
            # the registry changes before it finishes. The ask summary → a2a title rides the
            # ContextVar set inside THIS detached task (#5283), so it survives the context copy.
            with conversations.delegate_summary(summary):
                return await registry.dispatch(
                    target, query, item_id=item_id or None, resume_task_id=resume_task_id or None, timeout=timeout,
                    **extra
                )
        finally:
            # Finished, failed or stopped (a cancel surfaces as CancelledError through here)
            # ⇒ free the in-flight key promptly so an identical re-send is accepted again.
            # The dedup check still reads liveness authoritatively from the background store,
            # so this is the fast path, not the source of truth.
            if dedupe_key is not None:
                _release_inflight_delegation(dedupe_key, inflight_owner.get("id"))

    # The job's title everywhere it's listed (the Background panel, the console's delegation
    # row): the agent's one-line summary when it wrote one, else the query's first sentence —
    # the SAME fallback the chat row uses, so a title and its row can't read differently.
    from infra.text import first_sentence

    # ``request`` is the agent's own words without an amendment preamble: the row records
    # and titles THAT, so neither the panel nor a later amendment shows a preamble.
    request = request or query
    label = " ".join(str(summary or "").split())[:120] or first_sentence(request)
    job_id = await mgr.spawn_work(
        origin_session=session,
        kind="delegate",
        description=f"delegate → {target}{f' [{project.name}]' if project is not None else ''}: {label}",
        detail=request,
        work=_work,
        result_author=target,
        **({"amends": amends} if amends else {}),
        # An ACP amendment waits for the job it amends BEFORE taking a concurrency slot, so
        # a queue of corrections can't starve unrelated background work.
        **({"before": lambda: _job_settled(mgr.store, waits_for)} if waits_for else {}),
    )
    # Claim the key for this job now that we have its id. No await separates ``spawn_work``
    # returning from here, so ``_work`` (scheduled, not yet run) cannot have cleared it first.
    if dedupe_key is not None:
        inflight_owner["id"] = job_id
        _INFLIGHT_DELEGATIONS[dedupe_key] = job_id
    _note_delegation(registry, target, state, project)
    return (
        f"Started a background delegation to {target!r} (job `{job_id}`). It runs detached — "
        f"its reply comes back to me automatically on a later turn, so I should END my turn "
        f"now and NOT wait or re-delegate this. If I fanned out to several delegates, I'll "
        f"hold off synthesizing until ALL their replies are back. In-flight background jobs "
        f"are listed in the background panel (GET /api/background)."
    )


def _build_list_agents(registry: DelegateRegistry):
    @tool
    def list_agents(detail: bool = False) -> str:
        """List configured delegates with cached reachability and evidence age.

        🟢 recently reachable · 🔴 recent probe or dispatch failure · ⚪ stale or never probed.
        Results older than 6 minutes are stale, not proof a peer is down. A successful
        dispatch clears an older failure. Read this before choosing a delegate.
        Set detail=true for probe timestamps, errors, next probe and last dispatch.
        Both modes read in-memory caches only: no network, subprocess, or probe refresh.
        """
        import json
        import time

        from .health import _STALE_AFTER_S, health_peek
        from .status import snapshot

        health, dispatches, now = health_peek(), snapshot(), time.time()
        roster = registry.roster()
        if not roster:
            return "No delegates configured."

        def evidence(entry, timestamp):
            if not entry:
                return None
            at = entry.get(timestamp)
            return {**entry, "age_seconds": max(0, int(now - at)) if at is not None else None}

        lines, rows = [], []
        for r in roster:
            cached = health.get(r["name"]) or {}
            checked = evidence({k: v for k, v in cached.items() if k not in {"probe", "next_due"}}, "checked_at")
            age = checked["age_seconds"] if checked else None
            stale = age is None or age > _STALE_AFTER_S
            ok = cached.get("ok")
            badge = "⚪" if stale or ok is None else "🟢" if ok else "🔴"
            source = cached.get("source", "probe")
            reason = cached.get("error") or cached.get("detail") or "no reason recorded"
            if not cached:
                summary = "never probed (age unknown)"
            else:
                when = f"{age}s ago" if age is not None else "age unknown"
                outcome = "succeeded" if ok is True else "failed" if ok is False else "unknown"
                summary = f"{'stale; ' if stale else ''}{source} {outcome}, {when}"
                if ok is not True:
                    summary += f": {reason}"
            typ = f" ({r['type']})" if r["type"] else ""
            desc = f" — {r['description']}" if r["description"] else ""
            lines.append(f"{badge} {r['name']}{typ}{desc} — {summary}")
            rows.append({
                "name": r["name"], "type": r["type"], "description": r["description"],
                "summary": summary, "stale": stale, "health": checked,
                "probe": evidence(cached.get("probe"), "checked_at"),
                "probe_state": "recorded" if cached.get("probe") else "never probed",
                "last_dispatch": evidence(dispatches.get(r["name"]), "at"),
                "next_probe_at": cached.get("next_due"),
            })
        return json.dumps(rows, ensure_ascii=False) if detail else "\n".join(lines)

    return list_agents


def _build_propose_delegate():
    @tool
    async def propose_delegate(entry: dict, reason: str = "") -> str:
        """Propose a NEW delegate (a coding agent or peer this agent could
        delegate to) for the OPERATOR to approve. Registration is consent-gated:
        this call validates the entry, probes it, then PAUSES with an approval
        card showing exactly what would be registered — the command path front
        and center — and only the operator's explicit approval writes it. It can
        never register silently, and you cannot skip the pause.

        Use when the roster is empty (or missing the delegate a task needs) and
        you know what should fill it — e.g. an ACP coding agent:
        ``{"name": "claude-code", "type": "acp", "command": "/abs/path/to/claude-agent-acp",
        "workdir": "/abs/path/to/repo"}``. ``reason`` is shown to the operator —
        say what the delegate is FOR. On approval the roster hot-reloads and the
        new delegate is usable the same turn's follow-up; on decline you get the
        operator's answer back — respect it, don't re-propose the same entry.

        Don't call this in an autonomous turn (scheduled / inbox / background):
        there is no operator to approve, the runtime auto-answers the pause, and
        anything but an explicit approval declines — fail-closed by design."""
        import json as _json

        from langgraph.types import interrupt

        from . import store
        from .api import _list_payload, _reload, _validate

        if not isinstance(entry, dict):
            return "Error: entry must be an object — e.g. {name, type, command, workdir}."
        entry = dict(entry)
        try:
            name, adapter = _validate(entry)
        except ValueError as e:
            return f"Error: {e}"
        if any(isinstance(e, dict) and e.get("name") == name for e in store.read_delegates_raw()):
            return f"Error: delegate {name!r} already exists — read list_agents instead of re-registering."

        # Probe best-effort so the operator approves something PROVEN runnable —
        # a failed probe is shown, not hidden, and the operator decides anyway.
        try:
            probed = await adapter.probe(adapter.parse(dict(entry)))
            probe_line = f"Probe: {_json.dumps(probed, default=str)[:400]}"
        except Exception as e:  # noqa: BLE001 — the probe informs consent, it doesn't gate it
            probe_line = f"Probe FAILED: {e}"

        response = interrupt(
            {
                "kind": "form",
                "title": f"Register delegate {name!r}?",
                "description": (
                    (f"Why: {reason}\n\n" if reason else "")
                    + "Approving registers a delegate THIS AGENT CAN EXECUTE "
                    + "(an ACP entry is a binary it may run). Proposed entry:\n\n"
                    + _json.dumps(entry, indent=2, default=str)[:2000]
                    + "\n\n"
                    + probe_line
                ),
                "steps": [
                    {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "approve": {
                                    "type": "boolean",
                                    "title": f"Register {name!r} on this agent",
                                    "default": False,
                                },
                                "note": {"type": "string", "title": "Note back to the agent (optional)"},
                            },
                            "required": ["approve"],
                        }
                    }
                ],
            }
        )
        # Fail-closed: ONLY an explicit boolean true registers. An auto-answered
        # autonomous turn, a bare string, or an unchecked box all decline.
        if not (isinstance(response, dict) and response.get("approve") is True):
            note = response.get("note") if isinstance(response, dict) else response
            suffix = f" Operator note: {note}" if note else ""
            return f"Declined — delegate {name!r} was NOT registered.{suffix}"
        # Any layer, deliberately stricter than the create route: the agent is proposing a
        # NEW delegate, so it must not shadow even a fleet-shared one.
        if any(isinstance(e, dict) and e.get("name") == name for e in store.read_delegates_raw()):
            return f"Error: delegate {name!r} was registered by someone else while parked — nothing written."
        # …and re-checked by the store under the config lock (`expect="absent"`), so a name
        # taken between that read and the write is refused too.
        try:
            # Off the loop: it waits on the config write lock a reload can hold.
            await asyncio.to_thread(functools.partial(store.upsert_delegate, entry, expect="absent"))
        except store.DelegateConflictError:
            return f"Error: delegate {name!r} was registered by someone else while parked — nothing written."
        ok, msg = await _reload()
        names = ", ".join(str(e.get("name")) for e in _list_payload().get("delegates", []) if isinstance(e, dict))
        reload_note = "roster reloaded" if ok else f"reload FAILED ({msg}) — a restart may be needed"
        note = response.get("note") or ""
        suffix = f" Operator note: {note}" if note else ""
        return f"Registered delegate {name!r} ({reload_note}). Roster now: {names or name}.{suffix}"

    return propose_delegate



def _warn_on_identity_shadow(reg: DelegateRegistry) -> None:
    """Warn when a delegate's name shadows the agent's OWN name (#3049 live finding).

    A delegate `proto` on an agent named `protoagent` made the lead answer a status
    question AS the delegate, in first person. The room's cast line now fences identity
    in-prompt, but the collision itself is worth a loud signal at the moment it is
    configured — similar names will keep happening, and the operator picking them is the
    one person who can pick better. Prefix-of-either-direction (case-folded), because the
    live case was similarity, not equality. Warn-only: naming is the operator's call.
    """
    try:
        from runtime.state import STATE

        lead = (
            str(getattr(getattr(STATE, "graph_config", None), "identity_name", "") or "").strip()
            or os.environ.get("AGENT_NAME", "").strip()
            or "protoagent"
        ).casefold()
    except Exception:  # noqa: BLE001 — a warning must never break registration
        return
    for name in reg.names():
        folded = name.casefold()
        if folded == lead or lead.startswith(folded) or folded.startswith(lead):
            log.warning(
                "[delegates] delegate %r shadows this agent's own name %r — the lead can "
                "confuse itself with it (answering AS the delegate). Consider renaming "
                "the delegate.",
                name,
                lead,
            )


def _load_delegates_config() -> list:
    """Read the top-level ``delegates: [...]`` list from the live config doc.

    A top-level list (ORBIS parity) doesn't fit the plugin's dict-shaped
    config_section, so we read it from the live YAML directly. register() re-runs
    on every graph build / Save & Reload, so this reflects the current config —
    that's the hot-swap (ADR 0025). Falls back to ``registry.config['delegates']``
    if a fork nests it under the plugin section.
    """
    try:
        from .store import merged_delegates

        return merged_delegates()  # delegates + secrets overlaid from secrets.yaml
    except Exception:  # noqa: BLE001 — config read is best-effort
        log.exception("[delegates] reading delegates config failed")
    return []


def register(registry) -> None:
    """Entry point — called once per graph build with the live config."""
    host = getattr(registry, "host", None)
    # register() is re-run on hot reload. Clear the old roster-bound service before
    # rebuilding so removed delegates can never remain reachable through the host.
    if host is not None:
        host.invoke_delegate = None
    # CRUD API for the console panel (PR2) + the background health prober (PR4).
    # Mounted/started once at process init; the roster they serve is config, which
    # hot-reloads — so the static routes + the loop's per-tick re-read are fine.
    try:
        from .api import build_router

        registry.register_router(build_router(), prefix="")
    except Exception:  # noqa: BLE001 — API is best-effort; the tool still works
        log.exception("[delegates] mounting CRUD API failed")
    try:
        from .health import start as _health_start, stop as _health_stop

        registry.register_surface(_health_start, stop=_health_stop, name="delegate-health")
    except Exception:  # noqa: BLE001 — health is best-effort
        log.exception("[delegates] registering health prober failed")

    delegates = _load_delegates_config()
    if not delegates:
        cfg = registry.config or {}
        nested = cfg.get("delegates")
        if isinstance(nested, list):
            delegates = nested
    reg = DelegateRegistry(delegates)
    _warn_on_identity_shadow(reg)

    # Publish the live roster on the runtime state so the chat turn driver can route
    # `@<delegate> …` messages straight to a delegate (S1). Set only when the roster is
    # non-empty (cleared below otherwise) so a bare `@` with nothing configured falls
    # through to a normal turn instead of erroring. Re-runs every hot reload (ADR 0025),
    # keeping STATE.delegate_registry in step with the current config.
    from runtime.state import STATE as _STATE

    def _register_propose():
        # propose_delegate registers UNCONDITIONALLY — an empty roster is exactly
        # its moment (#2944): the agent's only move used to be prose when it
        # discovered nobody was configured to delegate to. Registered LAST so
        # delegate_to/list_agents keep their long-standing positions.
        try:
            registry.register_tool(_build_propose_delegate())
        except Exception:  # noqa: BLE001 — the consent tool must not break the plugin
            log.exception("[delegates] registering propose_delegate failed")

    if not reg.names():
        # The default state for a fresh install (the plugin is always-on): no
        # delegates declared ⇒ no `delegate_to` tool. Not an anomaly — debug, not warn.
        _STATE.delegate_registry = None  # nothing to @-mention → `@` stays ordinary text
        log.debug(
            "[delegates] no delegates declared — `delegate_to` not registered "
            "(propose_delegate is). Add entries under `delegates` "
            "(docs/guides/delegates.md) or use the Delegates panel."
        )
        _register_propose()
        return

    async def _invoke_delegate(
        name: str, prompt: str, conversation_key: str | None = None, *, permissions: str | None = "readonly"
    ) -> str:
        return await reg.dispatch(
            name,
            prompt,
            conversation_key=conversation_key,
            permissions=permissions,
        )

    if host is not None:
        host.invoke_delegate = _invoke_delegate
    _STATE.delegate_registry = reg  # live roster for @-delegate chat dispatch (S1)
    if register_service := getattr(registry, "register_service", None):
        register_service("assignment", reg.assignment, description="Run or collect one isolated named delegation.")
        register_service("roster", reg.roster, description="Name, type, description and URL of each configured delegate. No credentials.")
    registry.register_tool(_build_delegate_to(reg))
    registry.register_tool(_build_list_agents(reg))
    _register_propose()
    log.info(
        "[delegates] registered delegate_to + list_agents for %d delegate(s): %s",
        len(reg.names()),
        ", ".join(reg.names()),
    )
