# 0104 — The session turns read API: durable chat history has a server-side reader

Status: **Accepted** (Swap & Resume S5; umbrella: the swap-resume initiative)

**Amendment proposed by [ADR 0114](0114-console-browser-storage-budget.md)**: the primary
transcript store moves from `localStorage` to IndexedDB. "A non-empty local session wins"
still holds, now guarded by 0114's load barrier: a session that hasn't loaded is never treated as empty.

## Context

A chat session's rendered history lives in exactly one place: the browser's
`localStorage`, namespaced per agent slug. The server holds three durable
records — the A2A task store (every turn's status, artifacts, and per-frame
history), the LangGraph checkpoint (the model-facing thread), and the
trajectory (ADR 0102, refs not text) — and **none of them had a read API shaped
like "this session's turns."** Consequences, found by the swap-resume audit:

- A second device (or a fresh browser profile) sees an empty chat for a session
  the server knows everything about.
- The reattach path (S1) could replay a single task by id, but "what happened
  in this session while I was away" had no answer better than the one stuck
  message's task.
- Export (`/export`) renders Markdown for humans; nothing serves the
  console-shaped wire (status/artifacts/history) a client can actually replay.

## Decision

Two bearer-gated routes on the operator API:

```
GET /api/chat/sessions?limit=50
GET /api/chat/sessions/{session_id}/turns?limit=50
```

The bounded session index returns newest activity first as
`{"sessions": [{"session_id", "last_updated", "turn_count"}]}`. Discovery is
necessary because a fresh browser has no local session ids with which to call
the turns reader. It deliberately carries no transcript content; the console
only fetches turns for server-only or locally empty sessions.
Only `chat-` contexts are indexed: the same task store also contains Activity,
delegation, Fleet Room, and API contexts, none of which are console chat tabs.

`?parked=true` (#3957) narrows the index to the sessions whose **newest-created** turn
is parked on the operator (input-required / auth-required), newest first, each row
also carrying `last_state`. The newest-N cut alone can leave an older session that is
still waiting on an `ask_human` answer or an approval out of a fresh browser's restored
set. The console reads both indexes and pins up to 20 parked sessions into its 50, so a
pile of parked chats never crowds out the newest ones. A server that predates the flag
ignores it, and its rows carry no `last_state`, so the console pins nothing from them.

It reads the **A2A task store** (the SDK's `tasks` table — turns are keyed by
`context_id`, which IS the console session id) via the engine the server
already exposes (`STATE.a2a_task_engine`), ordered by `last_updated`, and
returns each turn's raw wire pieces plus conveniences:

```json
{"turns": [{"task_id", "rewound", "state", "last_updated", "text", "status", "artifacts", "history"}]}
```

`status`/`artifacts`/`history` are the SDK's stored JSON, untransformed — the
same shapes the console's A2A frame dispatcher already decodes, so a client
replays a turn through the exact code path the live stream uses (no second
mapping to drift). `text` is the joined artifact text for cheap consumers.

Each turn's `history` **opens with the operator's message as they saw it**
(`ROLE_USER`) — the record a rebuilt chat draws its user bubble from. The executor
puts it on the initial Task it enqueues: the SDK records the request message itself
only when an agent's first event is a status update, and drops it when the agent
supplies its own Task. (Through v0.164.0 that Task was bare, so those rows carry no
prompt and rebuild as answers only. They leave with the store's normal 24-hour
retention — except a turn that paused on a form or approval: nothing settles its row
(the console sends the answer as a fresh task) and paused rows are never swept, so it
stays until the chat is deleted or cleared.)

What is stored is the transcript's view of the message, not the model-facing request
(that is the live request, and the checkpoint): the SDK re-serializes the whole task
on every frame, and every console — an older one included — renders what it finds.

- A send the console marked with `display` (it prepended attachment context for the
  model) stores that bubble text instead of the document dump.
- A send marked `hidden` (an approval or dismissal resume, a regenerate, a goal
  kickoff) stores the message without text: no bubble, but it keeps the per-message
  incognito stamp a rebuilt tab recovers.
- A server-fired turn (scheduler, watch, background-resume…) stores none: its prompt
  is machine text that was never a bubble.
- The stored message is built field by field, never copied: ids and role, only the
  metadata the transcript reads back (`incognito`, `hidden`, `hitl_resume`,
  `origin`), its text capped at 16,000 characters, and a shell per attachment — name,
  type, a plain link; an inline payload (`raw` bytes, a `data:` URL, a data blob) is
  recorded as `omittedBytes`. So it is bounded and always serializable, whatever the
  client sent; a message the executor cannot shape is not stored, and the turn runs.

This covers the message that OPENS a task. A message the SDK itself appends — an A2A
client resuming a parked task on its id — is stored as that client sent it; the
console answers a form with a fresh task and never takes that path.

The route still returns `history` untransformed — the above is what the executor puts
there. The console also skips a prompt stamped `origin` or `hidden` and prefers
`display`, for rows another writer stored.

An interjection the agent read mid-turn is in that history too: the steer-consumed
marker carries the operator's text as the producer emitted it (what they typed, so no
shaping beyond the marker itself). A rebuilt transcript renders it as a user message at
the marker's position — the work above it, the work below it — which is where the live
transcript shows it, and lands the flattened answer on the trailing bubble: the
artifacts cannot say how much of the prose preceded the interjection.

The answer text is the lead's own model calls, nothing else: never a call made under
a tool — its body, a graph it runs (a workflow step), work it detached — nor a
middleware's internal call (the compaction summary; langchain marks those). Paragraph
breaks between the lead's calls are made by the producer, inside the streamed delta,
so for an ordinary turn the live stream and the stored text are the same string; a
goal-driven or autonomous auto-answer turn runs several passes and stores only its
final pass's text, as it always has.

The console consumes the index opportunistically at boot, and again while it stays
open: when the window comes back (visibility, focus) and every 60 s while visible,
single-flight and at least 10 s apart. Boot alone left a window
that stayed open blind to turns another device ran until a reload. Each index row also
carries `last_task_id`, the session's newest-CREATED turn: a copy that holds no turn by
that id (and has not already reconciled against it, `serverLastTaskId`) is behind even
when its own turn count is higher — it remembers turns the store has swept — which the
count alone reads as in step. `localStorage` stays
the primary store (it holds client-side niceties the task store doesn't —
ordered parts, per-message usage pins): a non-empty local session wins for the
turns it holds, while a missing or empty one is rebuilt from durable turns through
the same A2A reducers used by live and reattached turns. A non-empty local copy
the server has MORE turns for (the index's `turn_count` above the copy's own
turns and the count it last reconciled against) is behind — another client ran
turns in it after this cache was written — and is re-read: the server turns after
its newest one are added, a turn it held only as a running durable snapshot is
redrawn from the server's copy, and missing turns between shared anchors are
restored only when the host marks them as not rewound. The earlier prefix and
gaps before hidden regenerations stay out. The turns response retains the full
record and includes a boolean `rewound` from the stored task metadata. A copy whose own turn is still live
is left to its reattach until the next boot. Fetches are bounded and a
failed member/read leaves the local console usable. Each read captures the
eligible local session object; delete, clear, send, rename, or another local
edit before commit changes/removes that object and vetoes the stale result.
For a nonterminal turn hydration keeps the latest durable partial visible as a
fallback. It marks those replay-derived fields; every authoritative full Task
snapshot resets them immediately before replay. This matters when a subscription
emits its snapshot and then fails before a retry/GetTask emits the same snapshot:
reasoning/components/tools still apply exactly once, while a failed/cold
reattach that never receives a Task frame does not leave a blank bubble.

Explicit session retirement also removes that session's A2A task rows. Without
this invariant, the discovery route would resurrect a deliberately deleted tab
until the task store's normal TTL elapsed. Retirement also writes a durable,
non-evicting tombstone in the task database: an in-flight producer may save its row
again after deletion, and the index/turn reader must continue excluding that
late save. Count/age eviction is unsafe without a proven producer-liveness
bound. Clear-history uses `retire=false` because it keeps the tab/id alive; the
console disallows it while either a local or server-initiated turn is known to
be active because a reusable id has no tombstone protection against a
post-clear save. This is still a client-side liveness check: without a server
generation/compare-and-delete primitive, a producer can theoretically start in
the interval between that check and the delete request.

Closing an active goal with **Keep running** is neither clear nor retirement.
The console persists that session id in a separate local-dismissal set and
excludes it from boot hydration, so reload does not reopen a deliberately
detached goal tab. A future explicit **Open chat** action must first clear that
dismissal (`restoreDismissedSession`) and then hydrate the same durable id.

The auxiliary tombstone table is created lazily through `CREATE TABLE IF NOT
EXISTS` on the first index/turn read or retirement. Those nominal GET paths can
therefore perform a one-time schema write on an older database; subsequent
reads are ordinary queries.

## Consequences

- "This session's messages, including the in-flight turn" is finally a server
  answer — the in-flight task appears with its accumulated artifacts/history
  and a non-terminal state.
- Multi-device catch-up becomes buildable without protocol work.
- A fresh console discovers recent server-known sessions without downloading
  every transcript up front, and explicit deletion cannot resurrect them.
- Durable deletion intent grows with the number of retired session ids. Safe
  compaction requires a future proof that no producer can save those ids again.
- Recovery reaches only as far back as the A2A task store's current 24-hour
  terminal-task retention. The task store already persists every turn; changing
  that TTL is therefore also a user-visible history-depth decision. *(Decided — see the
  2026-11-11 amendment: console chats are kept until deleted.)*

## Rejected alternatives

- **Reading the LangGraph checkpoint** — model-facing (context frames,
  compaction stubs), not operator-facing; export_session already covers the
  human-readable need.
- **A new chat-history store** — a fourth durable record to keep consistent;
  the task store already has everything the wire needs.
- **Replaying via the events bus** — `chat.progress` is origin-gated and
  unretained by design (double-render prevention); the bus is a live channel,
  not a history store.

## Amendment — 2026-11-11: console chat history is kept until the chat is deleted

The history-depth decision this ADR left open is made (Josh). With the 24-hour sweep, a chat
older than a day existed only in the console caches of the devices that had seen it, so the
phone and the desktop app showed different histories.

- `sweep_expired_tasks` no longer deletes a console chat's rows (`context_id` starting
  `chat-`) on the TTL. They stay until the operator deletes the chat: a tombstoned chat's
  rows leave on the normal TTL, as before.
- Every other context — delegations, API calls, Activity, palette — keeps the 24-hour TTL,
  and paused (form/approval) rows are still never swept.
- Store growth now follows chat volume. `prune_superseded_progress` already keeps each stored
  turn compact; a cap or archive can follow if a store grows large.
- Chats swept before this change are gone from the server; each device keeps its own cached
  copy of them, as before.
