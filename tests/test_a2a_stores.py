"""Durable A2A stores + push-callback SSRF guard (stores.py).

Two capabilities the a2a-sdk migration dropped, restored on top of the SDK's
SQLite-backed ``DatabaseTaskStore`` / ``DatabasePushNotificationConfigStore``:

1. **Durability** — push-config + task state survive a process restart. Each
   test writes through one store instance, disposes its engine (simulating a
   restart), and reads through a *fresh* instance pointed at the same db file.
2. **SSRF guard** — the push-config callback URL is validated at set-time and
   at send-time. Loopback / RFC1918 / link-local targets are rejected; public
   targets and allowlisted hosts pass.
"""

from __future__ import annotations

import httpx
import pytest
from a2a.server.context import ServerCallContext
from a2a.types import TaskPushNotificationConfig

from a2a_impl import stores
from a2a_impl.stores import (
    ValidatingPushNotificationConfigStore,
    initialize_a2a_stores,
    is_safe_webhook_url,
    make_sqlite_engine,
    reap_orphaned_working_tasks,
    reconcile_interrupted_tasks,
    sweep_expired_tasks,
    sweep_orphaned_push_configs,
)
from a2a.server.tasks import DatabaseTaskStore


def _ctx() -> ServerCallContext:
    return ServerCallContext()


async def _fresh_push_store(db_path: str) -> tuple[ValidatingPushNotificationConfigStore, object]:
    engine = make_sqlite_engine(db_path)
    store = ValidatingPushNotificationConfigStore(engine)
    await store.initialize()
    return store, engine


# ── (a) durability: state survives a simulated restart ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.platform_sensitive
async def test_sqlite_connections_wait_for_a_writer(tmp_path):
    """A brief competing write must not fail task persistence (#5612)."""
    import asyncio
    import sqlite3

    from sqlalchemy import event, text

    path = str(tmp_path / "contended.db")
    engine = make_sqlite_engine(path)
    attempted = asyncio.Event()

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _writing(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("INSERT"):
            attempted.set()

    async def write(conn):
        await conn.execute(text("INSERT INTO entries VALUES (1)"))
        await conn.commit()

    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE entries (value INTEGER)"))
        # Simultaneous checkouts force two physical connections, not pool reuse.
        async with engine.connect() as first, engine.connect() as second:
            for conn in (first, second):
                assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar_one() >= 5000
                await conn.rollback()
            blocker = sqlite3.connect(path)
            try:
                blocker.execute("BEGIN IMMEDIATE")
                pending = asyncio.create_task(write(second))
                try:
                    await asyncio.wait_for(attempted.wait(), timeout=1)
                    # Prove the write is waiting while the other connection owns the lock.
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(asyncio.shield(pending), timeout=0.05)
                finally:
                    blocker.rollback()
                    await asyncio.wait_for(pending, timeout=2)
                assert (await first.execute(text("SELECT value FROM entries"))).scalar_one() == 1
            finally:
                blocker.close()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.platform_sensitive
async def test_sqlite_reader_does_not_block_a_writer_commit(tmp_path):
    """A busy timeout alone cannot let a writer commit past a held reader (#5612)."""
    import asyncio
    import sqlite3

    from sqlalchemy import text

    path = str(tmp_path / "readers.db")
    engine = make_sqlite_engine(path)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE entries (value INTEGER)"))
        reader = sqlite3.connect(path)
        try:
            reader.execute("BEGIN")
            assert reader.execute("SELECT * FROM entries").fetchall() == []
            async with engine.connect() as writer:
                await writer.execute(text("INSERT INTO entries VALUES (1)"))
                await asyncio.wait_for(writer.commit(), timeout=1)
            # The reader keeps its snapshot while a fresh read sees the committed write.
            assert reader.execute("SELECT * FROM entries").fetchall() == []
            reader.rollback()
            assert reader.execute("SELECT * FROM entries").fetchall() == [(1,)]
        finally:
            reader.close()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_push_config_survives_restart(tmp_path):
    """Write via one store instance; read via a fresh instance on the same db file."""
    db = str(tmp_path / "a2a-push.db")
    ctx = _ctx()

    store_a, engine_a = await _fresh_push_store(db)
    await store_a.set_info(
        "task-x",
        TaskPushNotificationConfig(task_id="task-x", id="cfg-1", url="https://8.8.8.8/hook", token="tok"),
        ctx,
    )
    await engine_a.dispose()  # simulate process exit

    store_b, engine_b = await _fresh_push_store(db)  # fresh instance, same file
    rows = await store_b.get_info("task-x", ctx)
    assert len(rows) == 1
    assert rows[0].url == "https://8.8.8.8/hook"
    assert rows[0].token == "tok"
    assert rows[0].id == "cfg-1"
    await engine_b.dispose()


@pytest.mark.asyncio
async def test_push_config_set_upserts_by_config_id(tmp_path):
    """Re-setting the same config id replaces the row rather than duplicating it — on the
    production (database-backed) store, not the SDK's in-memory one."""
    ctx = _ctx()
    store, engine = await _fresh_push_store(str(tmp_path / "a2a-push.db"))
    for url in ("https://8.8.8.8/one", "https://8.8.8.8/two"):
        await store.set_info("task-x", TaskPushNotificationConfig(task_id="task-x", id="cfg-1", url=url), ctx)
    rows = await store.get_info("task-x", ctx)
    assert [(r.id, r.url) for r in rows] == [("cfg-1", "https://8.8.8.8/two")]
    await engine.dispose()


@pytest.mark.asyncio
async def test_task_record_survives_restart(tmp_path):
    """A task persisted by one DatabaseTaskStore is visible to a fresh one."""
    from a2a.types import a2a_pb2

    db = str(tmp_path / "a2a-tasks.db")

    ctx = _ctx()
    engine_a = make_sqlite_engine(db)
    store_a = DatabaseTaskStore(engine_a)
    await store_a.initialize()
    task = a2a_pb2.Task(
        id="t-1",
        context_id="ctx-1",
        status=a2a_pb2.TaskStatus(state=a2a_pb2.TASK_STATE_COMPLETED),
    )
    await store_a.save(task, ctx)
    await engine_a.dispose()

    engine_b = make_sqlite_engine(db)
    store_b = DatabaseTaskStore(engine_b)
    await store_b.initialize()
    got = await store_b.get("t-1", ctx)
    assert got is not None
    assert got.id == "t-1"
    assert got.status.state == a2a_pb2.TASK_STATE_COMPLETED
    await engine_b.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("context_id,retained", [
    ("cc-test-thread", True), ("54a210fa-5593-484f-91d7-24ae5dd62b12", True),
    ("job:test", False), ("background:test", False), ("system:activity", False), ("palette-test", False),
])
async def test_task_ttl_sweep_evicts_old_rows(tmp_path, context_id, retained):
    """Outside threads survive two days and expire at eight; internal rows retain the 24h TTL."""
    from datetime import UTC, datetime, timedelta

    from a2a.types import a2a_pb2

    ctx = _ctx()
    db = str(tmp_path / "a2a-tasks.db")
    engine = make_sqlite_engine(db)
    store = DatabaseTaskStore(engine)
    await store.initialize()
    await store.save(a2a_pb2.Task(id="fresh", context_id=context_id), ctx)
    await store.save(a2a_pb2.Task(id="stale", context_id=context_id), ctx)

    # Backdate "stale" well past the 24h TTL directly in the table.
    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from a2a.server.models import TaskModel

    old = datetime.now(UTC) - timedelta(hours=48)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as session:
        await session.execute(update(TaskModel).where(TaskModel.id == "stale").values(last_updated=old))
        await session.commit()

    now = datetime.now(UTC)
    deleted = await sweep_expired_tasks(engine, now=now)
    assert deleted == (0 if retained else 1)
    assert (await store.get("stale", ctx) is not None) == retained
    if retained:
        assert await sweep_expired_tasks(engine, now=now + timedelta(days=6)) == 1
        assert await store.get("stale", ctx) is None
    assert await store.get("fresh", ctx) is not None
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted_chats", [[], ["chat-gone"]], ids=["no-tombstone-table", "with-tombstones"])
async def test_task_ttl_sweep_keeps_console_chats_until_deleted(tmp_path, deleted_chats):
    """Console chat history stays on the server until the chat is deleted (Josh 2026-11-11):
    phone and desktop rebuild a chat from these rows, so a 24h sweep made them diverge for
    anything older than a day. A deleted (tombstoned) chat's rows still leave on the TTL, and
    outside conversations expire after their listing window."""
    from datetime import UTC, datetime, timedelta

    from a2a.server.models import TaskModel
    from a2a.types import a2a_pb2
    from sqlalchemy import Column, DateTime, MetaData, String, Table, insert, update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    ctx = _ctx()
    engine = make_sqlite_engine(str(tmp_path / "a2a-tasks.db"))
    store = DatabaseTaskStore(engine)
    await store.initialize()
    rows = {"old-chat": "chat-kept", "old-gone": "chat-gone", "old-api": "api-ctx", "fresh-chat": "chat-new"}
    for task_id, context in rows.items():
        await store.save(a2a_pb2.Task(id=task_id, context_id=context), ctx)
    old = datetime.now(UTC) - timedelta(days=30)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as session:
        await session.execute(update(TaskModel).where(TaskModel.id != "fresh-chat").values(last_updated=old))
        await session.commit()
    if deleted_chats:
        tomb = Table(
            "chat_session_tombstones", MetaData(),
            Column("context_id", String(255), primary_key=True), Column("deleted_at", DateTime, nullable=False),
        )
        async with engine.begin() as conn:
            await conn.run_sync(tomb.metadata.create_all)
            for cid in deleted_chats:
                await conn.execute(insert(tomb).values(context_id=cid, deleted_at=datetime.now(UTC)))

    await sweep_expired_tasks(engine)

    assert await store.get("old-chat", ctx) is not None  # a month-old console chat survives
    assert await store.get("fresh-chat", ctx) is not None
    assert await store.get("old-api", ctx) is None  # beyond the conversations window
    gone = await store.get("old-gone", ctx)
    if deleted_chats:
        assert gone is None  # a deleted chat's rows still leave on the TTL
    else:
        assert gone is not None  # no tombstone table: nothing was deleted, so it is a live chat
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED"])
async def test_task_ttl_sweep_preserves_hitl_pauses(tmp_path, state):
    """A resumable input_required/auth_required pause must NOT be TTL-swept even
    when stale — its LangGraph checkpoint can still resume (a non-HITL stale task
    on the same sweep is still evicted)."""
    from datetime import UTC, datetime, timedelta

    from a2a.server.models import TaskModel
    from a2a.types import a2a_pb2
    from sqlalchemy import select, update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    ctx = _ctx()
    engine = make_sqlite_engine(str(tmp_path / "a2a-tasks.db"))
    store = DatabaseTaskStore(engine)
    await store.initialize()
    await store.save(a2a_pb2.Task(id="paused", context_id="c"), ctx)
    await store.save(a2a_pb2.Task(id="dead", context_id="c"), ctx)

    old = datetime.now(UTC) - timedelta(days=8)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as session:
        await session.execute(
            update(TaskModel)
            .where(TaskModel.id == "paused")
            .values(last_updated=old, status={"state": state})
        )
        await session.execute(
            update(TaskModel)
            .where(TaskModel.id == "dead")
            .values(last_updated=old, status={"state": "TASK_STATE_WORKING"})
        )
        await session.commit()

    deleted = await sweep_expired_tasks(engine)
    assert deleted == 1  # only the non-HITL stale row
    async with sm() as session:
        remaining = {r[0] for r in (await session.execute(select(TaskModel.id))).all()}
    assert "paused" in remaining  # resumable HITL pause survives the TTL
    assert "dead" not in remaining
    await engine.dispose()


@pytest.mark.asyncio
async def test_orphaned_push_config_sweep(tmp_path):
    """sweep_orphaned_push_configs drops push configs whose task is gone (ADR 0051),
    keeps configs for live tasks."""
    from a2a.types import a2a_pb2

    ctx = _ctx()
    task_engine = make_sqlite_engine(str(tmp_path / "a2a-tasks.db"))
    task_store = DatabaseTaskStore(task_engine)
    await task_store.initialize()
    await task_store.save(a2a_pb2.Task(id="live", context_id="c"), ctx)

    push_store, push_engine = await _fresh_push_store(str(tmp_path / "a2a-push.db"))
    for tid in ("live", "gone"):
        await push_store.set_info(
            tid,
            TaskPushNotificationConfig(task_id=tid, id="cfg", url="https://8.8.8.8/hook", token="t"),
            ctx,
        )

    swept = await sweep_orphaned_push_configs(task_engine, push_engine)
    assert swept == 1
    assert await push_store.get_info("gone", ctx) == []
    assert len(await push_store.get_info("live", ctx)) == 1
    await task_engine.dispose()
    await push_engine.dispose()


# ── (a2) restart reconciliation: interrupted tasks fail, not linger (#486) ───────


async def _seed_states(tmp_path) -> tuple:
    """A store seeded with one task per interesting state."""
    from a2a.types import a2a_pb2

    ctx = _ctx()
    engine = make_sqlite_engine(str(tmp_path / "a2a-tasks.db"))
    store = DatabaseTaskStore(engine)
    await store.initialize()
    for tid, state in [
        ("submitted", a2a_pb2.TASK_STATE_SUBMITTED),
        ("working", a2a_pb2.TASK_STATE_WORKING),
        ("waiting", a2a_pb2.TASK_STATE_INPUT_REQUIRED),
        ("done", a2a_pb2.TASK_STATE_COMPLETED),
    ]:
        await store.save(a2a_pb2.Task(id=tid, context_id="c", status=a2a_pb2.TaskStatus(state=state)), ctx)
    return store, engine, ctx


@pytest.mark.asyncio
async def test_reconcile_fails_only_interrupted_states(tmp_path):
    """submitted + working → failed; input_required + completed left alone."""
    from a2a.types import a2a_pb2

    store, engine, ctx = await _seed_states(tmp_path)
    n = await reconcile_interrupted_tasks(engine)
    assert n == 2  # only submitted + working

    assert (await store.get("submitted", ctx)).status.state == a2a_pb2.TASK_STATE_FAILED
    assert (await store.get("working", ctx)).status.state == a2a_pb2.TASK_STATE_FAILED
    # input_required is a resumable HITL/auth pause — must NOT be failed.
    assert (await store.get("waiting", ctx)).status.state == a2a_pb2.TASK_STATE_INPUT_REQUIRED
    assert (await store.get("done", ctx)).status.state == a2a_pb2.TASK_STATE_COMPLETED

    # the terminal failure carries an error message a caller can react to.
    failed = await store.get("submitted", ctx)
    assert failed.status.message.parts[0].text
    await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_is_idempotent(tmp_path):
    """A second pass touches nothing (already-failed isn't an interrupted state)."""
    store, engine, ctx = await _seed_states(tmp_path)
    assert await reconcile_interrupted_tasks(engine) == 2
    assert await reconcile_interrupted_tasks(engine) == 0
    await engine.dispose()


def _artifact_texts(task) -> list[tuple[str, str]]:
    return [(a.artifact_id, "".join(p.text for p in a.parts)) for a in task.artifacts]


@pytest.mark.asyncio
async def test_reconcile_appends_restart_notice_after_existing_artifacts(tmp_path):
    """A failed turn ends on the restart notice; what it already streamed stays, in order (#5832)."""
    from a2a.types import a2a_pb2

    from a2a_impl.stores import RESTART_NOTICE_TEXT

    store, engine, ctx = await _seed_states(tmp_path)
    await store.save(
        a2a_pb2.Task(
            id="partial",
            context_id="c",
            status=a2a_pb2.TaskStatus(state=a2a_pb2.TASK_STATE_WORKING),
            artifacts=[
                a2a_pb2.Artifact(artifact_id="partial-answer", parts=[a2a_pb2.Part(text="half an answer")]),
                a2a_pb2.Artifact(artifact_id="chart", parts=[a2a_pb2.Part(text="a chart")]),
            ],
        ),
        ctx,
    )
    assert await reconcile_interrupted_tasks(engine) == 3

    partial = await store.get("partial", ctx)
    assert partial.status.state == a2a_pb2.TASK_STATE_FAILED
    assert _artifact_texts(partial) == [
        ("partial-answer", "half an answer"),
        ("chart", "a chart"),
        ("partial-restart-notice", RESTART_NOTICE_TEXT),
    ]
    for tid in ("submitted", "working"):
        task = await store.get(tid, ctx)
        assert task.status.state == a2a_pb2.TASK_STATE_FAILED
        assert _artifact_texts(task) == [(f"{tid}-restart-notice", RESTART_NOTICE_TEXT)]
    assert RESTART_NOTICE_TEXT == (
        "A restart cut this turn off. Its last tool calls may or may not have run, "
        "so check their results before repeating them."
    )
    await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_notice_skips_paused_completed_and_spared(tmp_path):
    """input_required, completed and spared ids keep their state and get no notice (#5832)."""
    from a2a.types import a2a_pb2

    store, engine, ctx = await _seed_states(tmp_path)
    assert await reconcile_interrupted_tasks(engine, spare_task_ids=["working"]) == 1

    assert (await store.get("working", ctx)).status.state == a2a_pb2.TASK_STATE_WORKING
    assert (await store.get("waiting", ctx)).status.state == a2a_pb2.TASK_STATE_INPUT_REQUIRED
    assert (await store.get("done", ctx)).status.state == a2a_pb2.TASK_STATE_COMPLETED
    for tid in ("working", "waiting", "done"):
        assert _artifact_texts(await store.get(tid, ctx)) == [], tid
    assert len((await store.get("submitted", ctx)).artifacts) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_twice_adds_the_notice_once(tmp_path):
    """A second boot pass leaves the failed turn's single notice alone (#5832)."""
    from a2a_impl.stores import _with_restart_notice

    store, engine, ctx = await _seed_states(tmp_path)
    await reconcile_interrupted_tasks(engine)
    assert await reconcile_interrupted_tasks(engine) == 0
    for tid in ("submitted", "working"):
        assert len((await store.get(tid, ctx)).artifacts) == 1, tid
    # And the append itself is idempotent on an already-noticed list.
    once = _with_restart_notice("t", [{"artifactId": "t-answer", "parts": [{"text": "x"}]}])
    assert _with_restart_notice("t", once) == once
    await engine.dispose()


@pytest.mark.asyncio
async def test_initialize_reconciles_before_sweep(tmp_path):
    """initialize_a2a_stores fails interrupted tasks at boot so they surface as
    terminal `failed` (not silently deleted)."""
    from a2a.types import a2a_pb2

    store, engine, ctx = await _seed_states(tmp_path)
    push_store = ValidatingPushNotificationConfigStore(engine)
    await initialize_a2a_stores(store, push_store)

    assert (await store.get("submitted", ctx)).status.state == a2a_pb2.TASK_STATE_FAILED
    assert (await store.get("working", ctx)).status.state == a2a_pb2.TASK_STATE_FAILED
    await engine.dispose()


# ── (a3) orphaned-WORKING reaper: producer vanished without a trace (#3418) ──────


async def _fresh_task_store(tmp_path):
    """A fresh DatabaseTaskStore + its engine over a real sqlite file."""
    engine = make_sqlite_engine(str(tmp_path / "a2a-tasks.db"))
    store = DatabaseTaskStore(engine)
    await store.initialize()
    return store, engine


def _agent_msg():
    """A plain (non-reasoning) agent message — recorded 'history' for the reaper."""
    from a2a.types import a2a_pb2

    return a2a_pb2.Message(role=a2a_pb2.ROLE_AGENT, parts=[a2a_pb2.Part(text="working")])


def _artifact():
    """A recorded artifact — the other 'productive' discriminator for the reaper."""
    from a2a.types import a2a_pb2

    return a2a_pb2.Artifact(artifact_id="a1", parts=[a2a_pb2.Part(text="partial")])


async def _seed_task(store, engine, ctx, tid, *, state, age_s, now, history=(), artifacts=()):
    """Save a task in ``state`` with optional recorded history/artifacts, then backdate
    its ``last_updated`` to ``now - age_s`` (store.save leaves it null without a status
    timestamp, so age is controlled here)."""
    from datetime import timedelta

    from a2a.server.models import TaskModel
    from a2a.types import a2a_pb2
    from sqlalchemy import update as _update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    task = a2a_pb2.Task(
        id=tid,
        context_id="c",
        status=a2a_pb2.TaskStatus(state=getattr(a2a_pb2, state)),
        history=list(history),
        artifacts=list(artifacts),
    )
    await store.save(task, ctx)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        await s.execute(
            _update(TaskModel).where(TaskModel.id == tid).values(last_updated=now - timedelta(seconds=age_s))
        )
        await s.commit()


@pytest.mark.asyncio
async def test_reaper_fails_orphan_at_birth_past_grace(tmp_path):
    """r1: a WORKING task with NO history and NO artifacts, older than the birth grace,
    becomes FAILED with an orphaned-before-progress diagnosis."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(store, engine, ctx, "orphan", state="TASK_STATE_WORKING", age_s=400, now=now)

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert n == 1
    got = await store.get("orphan", ctx)
    assert got.status.state == a2a_pb2.TASK_STATE_FAILED
    text = got.status.message.parts[0].text
    assert "never produced" in text and "startup grace" in text
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_counts_a_prompt_only_history_as_orphan_at_birth(tmp_path):
    """r1 × ADR 0104: every task's history now OPENS with the operator's prompt (the
    executor puts it on the initial Task so the durable turn can be rebuilt). A producer
    that died before its first frame therefore leaves that prompt behind and nothing
    else — "empty history" can no longer be the signal. Only AGENT-authored history or
    an artifact makes a task productive; otherwise it is reaped on the birth grace, with
    the never-produced diagnosis, and the prompt stays on the row."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    prompt = a2a_pb2.Message(role=a2a_pb2.ROLE_USER, parts=[a2a_pb2.Part(text="list the workspace")])
    await _seed_task(store, engine, ctx, "orphan", state="TASK_STATE_WORKING", age_s=400, now=now, history=[prompt])

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert n == 1
    got = await store.get("orphan", ctx)
    assert got.status.state == a2a_pb2.TASK_STATE_FAILED
    assert "never produced" in got.status.message.parts[0].text
    assert [m.parts[0].text for m in got.history] == ["list the workspace"]  # nothing deleted
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_keeps_orphan_within_grace(tmp_path):
    """r1 boundary: a just-started WORKING task with no output yet is left WORKING while
    it is still inside the birth grace (a slow first frame must not be reaped)."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(store, engine, ctx, "fresh-orphan", state="TASK_STATE_WORKING", age_s=100, now=now)

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert n == 0
    assert (await store.get("fresh-orphan", ctx)).status.state == a2a_pb2.TASK_STATE_WORKING
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_keeps_productive_task_within_idle(tmp_path):
    """r2: a WORKING task that recorded history and whose last update is newer than the
    idle threshold stays WORKING — even though it is already older than the birth grace
    (this is the whole discriminator: productive tasks use the LONGER window)."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    # age 600s: past the 300s birth grace, but well under the 1800s idle threshold.
    await _seed_task(
        store, engine, ctx, "productive", state="TASK_STATE_WORKING", age_s=600, now=now, history=[_agent_msg()]
    )

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert n == 0
    assert (await store.get("productive", ctx)).status.state == a2a_pb2.TASK_STATE_WORKING
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_fails_idle_productive_task(tmp_path):
    """r3: a once-productive WORKING task (here: recorded an artifact) idle past the idle
    threshold becomes FAILED with an idle/producer-lost diagnosis."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(
        store, engine, ctx, "stalled", state="TASK_STATE_WORKING", age_s=2000, now=now, artifacts=[_artifact()]
    )

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert n == 1
    got = await store.get("stalled", ctx)
    assert got.status.state == a2a_pb2.TASK_STATE_FAILED
    text = got.status.message.parts[0].text
    assert "went silent" in text and "idle threshold" in text
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_never_touches_protected_states(tmp_path):
    """r4: SUBMITTED / COMPLETED / FAILED / CANCELED / INPUT_REQUIRED / AUTH_REQUIRED are
    never reaped, however stale — only WORKING is eligible."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    protected = [
        "TASK_STATE_SUBMITTED",
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_INPUT_REQUIRED",
        "TASK_STATE_AUTH_REQUIRED",
    ]
    for i, state in enumerate(protected):
        # Very stale, and a mix of produced/not-produced, to prove state (not age or
        # history shape) is the gate.
        await _seed_task(
            store,
            engine,
            ctx,
            state,
            state=state,
            age_s=99_999,
            now=now,
            history=[_agent_msg()] if i % 2 else [],
        )

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=1, idle_after_s=1, now=now)
    assert n == 0
    for state in protected:
        assert (await store.get(state, ctx)).status.state == getattr(a2a_pb2, state)
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_is_idempotent_and_deletes_nothing(tmp_path):
    """r5: the sweep is idempotent (a second pass reaps nothing) and never deletes a row —
    a reaped task stays fetchable so the console's terminal watchdog can settle the spinner."""
    from datetime import UTC, datetime

    from a2a.server.models import TaskModel
    from a2a.types import a2a_pb2
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(store, engine, ctx, "orphan", state="TASK_STATE_WORKING", age_s=400, now=now)
    await _seed_task(
        store, engine, ctx, "stalled", state="TASK_STATE_WORKING", age_s=2000, now=now, history=[_agent_msg()]
    )
    await _seed_task(store, engine, ctx, "live", state="TASK_STATE_WORKING", age_s=10, now=now, history=[_agent_msg()])
    await _seed_task(store, engine, ctx, "done", state="TASK_STATE_COMPLETED", age_s=99_999, now=now)

    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as s:
        before = (await s.execute(select(func.count()).select_from(TaskModel))).scalar()

    assert await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now) == 2
    assert await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now) == 0

    async with sm() as s:
        after = (await s.execute(select(func.count()).select_from(TaskModel))).scalar()
    assert after == before  # nothing deleted

    # Reaped rows are terminal but still fetchable; the live/protected rows are untouched.
    assert (await store.get("orphan", ctx)).status.state == a2a_pb2.TASK_STATE_FAILED
    assert (await store.get("stalled", ctx)).status.state == a2a_pb2.TASK_STATE_FAILED
    assert (await store.get("live", ctx)).status.state == a2a_pb2.TASK_STATE_WORKING
    assert (await store.get("done", ctx)).status.state == a2a_pb2.TASK_STATE_COMPLETED
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_disabled_windows_are_bounded(tmp_path):
    """A non-positive window disables that arm (bounded input validation): with the birth
    grace off, an ancient orphan is left WORKING instead of being reaped at age 0."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(store, engine, ctx, "orphan", state="TASK_STATE_WORKING", age_s=99_999, now=now)

    # birth grace disabled → orphan arm is off; idle arm doesn't apply (no history/artifacts).
    n = await reap_orphaned_working_tasks(engine, birth_grace_s=0, idle_after_s=1800, now=now)
    assert n == 0
    assert (await store.get("orphan", ctx)).status.state == a2a_pb2.TASK_STATE_WORKING
    await engine.dispose()


def test_reaper_default_windows_clear_the_stall_guard():
    """Regression (#3418 review): both default reap windows must sit ABOVE the executor's
    silent-stream stall window, so a genuinely-alive turn that is merely slow to its first
    frame (empty history/artifacts, so it lands in the orphan-at-birth arm) is failed by
    ``_stall_guarded`` FIRST and never preempted by the reaper. A birth grace shorter than
    ``turn_stall_timeout_seconds`` would clobber a live task waiting on its first frame."""
    from graph.config import LangGraphConfig

    stall_window = LangGraphConfig.turn_stall_timeout_seconds  # 900s default
    assert stores._DEFAULT_REAP_BIRTH_GRACE_S > stall_window
    assert stores._DEFAULT_REAP_IDLE_S > stall_window


# ── a NULL last_updated must not make a row unreapable (review finding, #3418) ──────


@pytest.mark.asyncio
async def test_reaper_ages_a_null_last_updated_row_by_its_status_timestamp(tmp_path):
    """The reaper used to `continue` past any row whose `last_updated` was NULL, leaving
    it "for restart reconciliation" — and a restart is the one event this reaper exists
    NOT to depend on. So a producer that died without one left the task WORKING forever
    and the console spinner never settled.

    NULL is not rare: `_seed_task`'s own docstring records that `store.save` leaves the
    column null when the status carries no timestamp. The A2A TaskStatus does carry its
    own `timestamp`, so the row still has a real age.
    """
    from datetime import UTC, datetime, timedelta

    from a2a.server.models import TaskModel
    from a2a.types import a2a_pb2
    from sqlalchemy import update as _update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(store, engine, ctx, "nullts", state="TASK_STATE_WORKING", age_s=0, now=now)

    # NULL the column and put the age in the status timestamp instead — the shape a row
    # saved without an explicit last_updated actually has.
    stamp = (now - timedelta(seconds=4000)).isoformat().replace("+00:00", "Z")
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as sess:
        await sess.execute(
            _update(TaskModel)
            .where(TaskModel.id == "nullts")
            .values(last_updated=None, status={"state": "TASK_STATE_WORKING", "timestamp": stamp})
        )
        await sess.commit()

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert n == 1
    got = await store.get("nullts", ctx)
    assert got.status.state == a2a_pb2.TASK_STATE_FAILED
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_still_declines_a_row_with_no_timestamp_anywhere(tmp_path):
    """The narrow case that remains. With neither `last_updated` nor a status timestamp
    there is genuinely no age, and inventing one risks failing a task created
    milliseconds ago — so this still declines rather than guessing."""
    from datetime import UTC, datetime

    from a2a.server.models import TaskModel
    from a2a.types import a2a_pb2
    from sqlalchemy import update as _update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    await _seed_task(store, engine, ctx, "nots", state="TASK_STATE_WORKING", age_s=0, now=now)

    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as sess:
        await sess.execute(
            _update(TaskModel)
            .where(TaskModel.id == "nots")
            .values(last_updated=None, status={"state": "TASK_STATE_WORKING"})
        )
        await sess.commit()

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=1, idle_after_s=1, now=now)
    assert n == 0
    got = await store.get("nots", ctx)
    assert got.status.state == a2a_pb2.TASK_STATE_WORKING
    await engine.dispose()


# ── the thresholds must track the CONFIGURED stall window (review finding) ───────────


def test_reap_thresholds_scale_with_a_longer_configured_stall_window():
    """An operator who raises `turn_stall_timeout_seconds` past the reaper's fixed 20m/30m
    would otherwise have their own setting silently overridden — the reaper would fail
    turns they had explicitly allowed to run. The invariant is "the stall guard fires
    first", and only a ratio holds it at every setting."""
    birth, idle = stores.reap_thresholds_for(3600)
    assert birth > 3600 and idle > birth


def test_reap_thresholds_never_go_below_their_documented_floor():
    """A SHORTER stall window must not buy earlier reaping: 20m/30m are floors. Lowering
    the stall timeout tightens the guard that owns live streams, not this backstop."""
    assert stores.reap_thresholds_for(60) == (
        stores._DEFAULT_REAP_BIRTH_GRACE_S,
        stores._DEFAULT_REAP_IDLE_S,
    )
    # An unset/zero/None config falls back to the shipped defaults rather than reaping at 0.
    for missing in (None, 0):
        assert stores.reap_thresholds_for(missing) == (
            stores._DEFAULT_REAP_BIRTH_GRACE_S,
            stores._DEFAULT_REAP_IDLE_S,
        )


def test_reap_thresholds_at_the_default_match_the_shipped_constants():
    """The ratio is derived FROM the 900s default, so feeding that default back must
    reproduce the constants exactly — otherwise the refactor moved the shipped behavior."""
    from graph.config import LangGraphConfig

    assert stores.reap_thresholds_for(LangGraphConfig.turn_stall_timeout_seconds) == (
        stores._DEFAULT_REAP_BIRTH_GRACE_S,
        stores._DEFAULT_REAP_IDLE_S,
    )


@pytest.mark.asyncio
async def test_reaper_default_birth_grace_keeps_live_slow_first_frame(tmp_path):
    """A WORKING orphan-at-birth still inside the stall window is left WORKING under the
    DEFAULT birth grace — the executor's stall guard, not the reaper, owns a slow-first-frame
    turn. Runs the reaper with its shipped defaults (no explicit windows) to prove the
    default is safe, not just an explicitly-passed large value."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2
    from graph.config import LangGraphConfig

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    # Age just past the stall window but well under the default birth grace: a turn the
    # stall guard is still responsible for must survive the reaper's default sweep.
    age = int(LangGraphConfig.turn_stall_timeout_seconds) + 60
    await _seed_task(store, engine, ctx, "slow-first-frame", state="TASK_STATE_WORKING", age_s=age, now=now)

    n = await reap_orphaned_working_tasks(engine, now=now)  # shipped defaults
    assert n == 0
    assert (await store.get("slow-first-frame", ctx)).status.state == a2a_pb2.TASK_STATE_WORKING
    await engine.dispose()


@pytest.mark.asyncio
async def test_reaper_cas_skips_task_that_revived_after_scan(tmp_path, monkeypatch):
    """Concurrency guard: a WORKING orphan classified as reap-eligible at scan time that
    becomes productive *before* the UPDATE lands — its producer revives, streams a frame,
    and bumps ``last_updated`` — must NOT be clobbered to FAILED. The reaper fails a row
    under a compare-and-swap on the exact ``last_updated`` it scanned (not a blind "still
    WORKING" write), so a row that moved on under it matches zero rows. Regression for a
    review finding: predicating only on id + WORKING overwrites a re-productive turn."""
    import sqlite3
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    db = str(tmp_path / "a2a-tasks.db")
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    # Orphan-at-birth already past the birth grace → eligible for reaping when scanned.
    await _seed_task(store, engine, ctx, "orphan", state="TASK_STATE_WORKING", age_s=400, now=now)

    original = stores._failed_status_blob
    fired = {"n": 0}

    def _revive_then_blob(ts, text):
        # Fire once, in the window between the reaper's scan and its UPDATE: simulate a
        # concurrent productive save committing on a separate connection — bump last_updated
        # (what every SDK save rewrites) and record history, so the row is now productive
        # but STILL WORKING (proving the CAS, not the state predicate, is what protects it).
        if fired["n"] == 0:
            fired["n"] += 1
            conn = sqlite3.connect(db)
            conn.execute(
                "UPDATE tasks SET last_updated = ?, history = ? WHERE id = 'orphan'",
                (
                    now.strftime("%Y-%m-%d %H:%M:%S.%f"),
                    '[{"role": "ROLE_AGENT", "parts": [{"text": "revived"}]}]',
                ),
            )
            conn.commit()
            conn.close()
        return original(ts, text)

    monkeypatch.setattr(stores, "_failed_status_blob", _revive_then_blob)

    n = await reap_orphaned_working_tasks(engine, birth_grace_s=300, idle_after_s=1800, now=now)
    assert fired["n"] == 1  # the reaper DID classify it as reap-eligible and reach the UPDATE
    assert n == 0  # ...but the CAS matched zero rows — the revived turn was not clobbered
    got = await store.get("orphan", ctx)
    assert got.status.state == a2a_pb2.TASK_STATE_WORKING  # still WORKING, not FAILED
    assert len(got.history) == 1  # the revived producer's frame survived intact
    await engine.dispose()


@pytest.mark.asyncio
async def test_restart_spared_tasks_exempt_from_sweep_and_reaper_until_finalized(tmp_path):
    """ADR 0129 D7: a restart-spared WORKING row keeps its pre-crash ``last_updated``,
    so after long downtime the TTL sweep would delete it and the orphaned-WORKING
    reaper would fail it MID-RESUME. Both janitors skip registered ids;
    ``finalize_interrupted_task`` releases the id, restoring normal aging."""
    from datetime import UTC, datetime

    from a2a.types import a2a_pb2

    now = datetime.now(UTC)
    store, engine = await _fresh_task_store(tmp_path)
    ctx = _ctx()
    # Both are far past every TTL/reaper window; only "spared" is under D7 recovery.
    await _seed_task(store, engine, ctx, "spared", state="TASK_STATE_WORKING", age_s=8 * 86400, now=now)
    await _seed_task(store, engine, ctx, "doomed", state="TASK_STATE_WORKING", age_s=8 * 86400, now=now)
    stores.mark_restart_spared_tasks({"spared"})
    try:
        assert await sweep_expired_tasks(engine, now=now) == 1  # "doomed" kept today's TTL
        assert await reap_orphaned_working_tasks(engine, birth_grace_s=1, idle_after_s=1, now=now) == 0
        kept = await store.get("spared", ctx)
        assert kept.status.state == a2a_pb2.TASK_STATE_WORKING  # untouched mid-recovery
        assert await store.get("doomed", ctx) is None

        # Recovery disposes the task: the real outcome lands and the exemption lifts.
        assert await stores.finalize_interrupted_task(engine, "spared", state="completed", text="done")
        assert stores.restart_spared_task_ids() == frozenset()
        got = await store.get("spared", ctx)
        assert got.status.state == a2a_pb2.TASK_STATE_COMPLETED
    finally:
        stores.mark_restart_spared_tasks(())  # no registry state may leak across tests
        await engine.dispose()


# ── (b) SSRF guard: reject private/loopback, accept public ──────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/hook",  # loopback
        "http://localhost/hook",  # loopback by name
        "http://10.0.0.1/hook",  # RFC1918
        "http://192.168.1.5/hook",  # RFC1918
        "http://172.16.0.9/hook",  # RFC1918
        "http://169.254.169.254/latest",  # link-local (cloud metadata)
        "http://[::1]/hook",  # IPv6 loopback
        "ftp://example.com/hook",  # non-http scheme
        "not-a-url",  # unparseable
    ],
)
def test_ssrf_guard_rejects_unsafe(url):
    assert is_safe_webhook_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://8.8.8.8/hook",  # public literal IP (no DNS needed)
        "http://93.184.216.34/hook",  # public literal IP
    ],
)
def test_ssrf_guard_accepts_public(url):
    """Public-IP literals so the accept path stays network-independent (CI may
    have no egress); a Tailscale/cloud public-IP callback is the real use case."""
    assert is_safe_webhook_url(url) is True


def test_ssrf_guard_honors_host_allowlist(monkeypatch):
    """A hostname in PUSH_NOTIFICATION_ALLOWED_HOSTS bypasses the IP check."""
    # automaker-server resolves to an RFC1918 docker address by design.
    monkeypatch.setenv("PUSH_NOTIFICATION_ALLOWED_HOSTS", "automaker-server")
    assert is_safe_webhook_url("http://automaker-server:7860/hook") is True
    # Anything not on the list still gets the IP check (and rejected).
    assert is_safe_webhook_url("http://10.0.0.1/hook") is False


@pytest.mark.asyncio
async def test_set_info_rejects_unsafe_callback(tmp_path):
    """Set-time guard: a private callback URL raises and is not persisted."""
    db = str(tmp_path / "a2a-push.db")
    store, engine = await _fresh_push_store(db)
    ctx = _ctx()
    with pytest.raises(ValueError):
        await store.set_info(
            "task-bad",
            TaskPushNotificationConfig(task_id="task-bad", url="http://127.0.0.1/x"),
            ctx,
        )
    assert await store.get_info("task-bad", ctx) == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_set_info_accepts_public_callback(tmp_path):
    db = str(tmp_path / "a2a-push.db")
    store, engine = await _fresh_push_store(db)
    ctx = _ctx()
    await store.set_info(
        "task-ok",
        TaskPushNotificationConfig(task_id="task-ok", url="https://8.8.8.8/hook"),
        ctx,
    )
    rows = await store.get_info("task-ok", ctx)
    assert len(rows) == 1 and rows[0].url == "https://8.8.8.8/hook"
    await engine.dispose()


@pytest.mark.asyncio
async def test_send_time_guard_blocks_private_without_network(tmp_path):
    """The send-time backstop returns False (no POST) for an unsafe URL."""
    db = str(tmp_path / "a2a-push.db")
    store, engine = await _fresh_push_store(db)
    async with httpx.AsyncClient() as client:
        sender = stores.build_push_sender(store, client)
        ok = await sender._dispatch_notification(
            None,
            TaskPushNotificationConfig(task_id="t", url="http://127.0.0.1/x"),
            "t",
        )
        assert ok is False
    await engine.dispose()


@pytest.mark.asyncio
async def test_async_paths_resolve_dns_off_the_event_loop(tmp_path, monkeypatch):
    """Both async guard call sites run ``is_safe_webhook_url`` via
    ``asyncio.to_thread``, so a slow resolver can't stall the whole process:
    ``getaddrinfo`` must execute on a worker thread, not the loop's thread."""
    import threading

    loop_thread = threading.get_ident()
    resolver_threads: list[int] = []

    def _recording_getaddrinfo(host, port, *args, **kwargs):
        resolver_threads.append(threading.get_ident())
        # (family, type, proto, canonname, sockaddr) for a public address.
        return [(2, 1, 6, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(stores.socket, "getaddrinfo", _recording_getaddrinfo)

    db = str(tmp_path / "a2a-push.db")
    store, engine = await _fresh_push_store(db)
    # Set-time path (hostname URL so the guard actually resolves).
    await store.set_info(
        "task-dns",
        TaskPushNotificationConfig(task_id="task-dns", url="https://hooks.example.test/x"),
        _ctx(),
    )
    assert resolver_threads, "set_info never hit the resolver"
    assert all(t != loop_thread for t in resolver_threads)

    # Send-time path: the guard re-resolves before the POST; refuse via a
    # resolver that "now" returns a private address — still off the loop.
    resolver_threads.clear()
    monkeypatch.setattr(
        stores.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: (
            resolver_threads.append(threading.get_ident()),
            [(2, 1, 6, "", ("10.0.0.1", 0))],
        )[1],
    )
    async with httpx.AsyncClient() as client:
        sender = stores.build_push_sender(store, client)
        ok = await sender._dispatch_notification(
            None,
            TaskPushNotificationConfig(task_id="task-dns", url="https://hooks.example.test/x"),
            "task-dns",
        )
    assert ok is False
    assert resolver_threads and all(t != loop_thread for t in resolver_threads)
    await engine.dispose()


# ── (c) upgrade guard: legacy pre-SDK 'tasks' table is dropped + recreated ──────


async def _make_legacy_tasks_db(db_path: str, rows: int = 2) -> None:
    """Create the bespoke pre-#443 ``tasks`` schema (no ``id`` column) + some rows,
    mimicking a db file left by the old a2a_task_store before the SDK migration."""
    from sqlalchemy import text

    engine = make_sqlite_engine(db_path)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE tasks ("
                "task_id TEXT PRIMARY KEY, state TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, data TEXT NOT NULL)"
            )
        )
        for i in range(rows):
            await conn.execute(
                text("INSERT INTO tasks (task_id, state, updated_at, data) VALUES (:i, 'working', '2026-01-01', '{}')"),
                {"i": f"legacy-{i}"},
            )
    await engine.dispose()


@pytest.mark.asyncio
async def test_drop_legacy_task_table_drops_bespoke_schema(tmp_path):
    """A legacy ``tasks`` table (no ``id``) is detected and dropped → True."""
    from sqlalchemy import text

    db = str(tmp_path / "a2a-tasks.db")
    await _make_legacy_tasks_db(db)

    engine = make_sqlite_engine(db)
    dropped = await stores.drop_legacy_task_table(engine)
    assert dropped is True
    async with engine.begin() as conn:
        cols = [r[1] for r in (await conn.execute(text("PRAGMA table_info('tasks')"))).fetchall()]
    assert cols == []  # table gone; create_all will rebuild it
    await engine.dispose()


@pytest.mark.asyncio
async def test_drop_legacy_task_table_noop_on_fresh_and_sdk_schema(tmp_path):
    """No-op (False) when the table is absent, and again once the SDK schema exists."""
    db = str(tmp_path / "a2a-tasks.db")

    engine = make_sqlite_engine(db)
    # Fresh db, no tasks table yet.
    assert await stores.drop_legacy_task_table(engine) is False

    # SDK schema present (has ``id``) → must be left untouched.
    store = DatabaseTaskStore(engine)
    await store.initialize()
    assert await stores.drop_legacy_task_table(engine) is False
    await engine.dispose()


@pytest.mark.asyncio
async def test_initialize_recreates_sdk_schema_over_legacy_db(tmp_path):
    """End-to-end: a legacy db survives initialize_a2a_stores and a task round-trips
    (regression for 'no such column: tasks.id')."""
    from a2a.types import a2a_pb2

    db = str(tmp_path / "a2a-tasks.db")
    await _make_legacy_tasks_db(db)

    task_engine = make_sqlite_engine(db)
    task_store = DatabaseTaskStore(task_engine)
    push_store, push_engine = await _fresh_push_store(str(tmp_path / "a2a-push.db"))

    await initialize_a2a_stores(task_store, push_store)

    ctx = _ctx()
    task = a2a_pb2.Task(
        id="t-new",
        context_id="ctx-new",
        status=a2a_pb2.TaskStatus(state=a2a_pb2.TASK_STATE_COMPLETED),
    )
    await task_store.save(task, ctx)  # would 500 with the legacy schema
    got = await task_store.get("t-new", ctx)
    assert got is not None and got.id == "t-new"

    await task_engine.dispose()
    await push_engine.dispose()


# ── (c) reasoning coalescing (#1710) ─────────────────────────────────────────────

REASONING_MIME = "application/vnd.protolabs.reasoning-v1+json"


def _reasoning_part(text: str):
    """A reasoning-v1 DataPart in the exact shape the executor emits — built via
    the executor's own packer so the store's parser stays locked to it."""
    from a2a_impl.executor import _data_part_proto

    return _data_part_proto({"text": text}, REASONING_MIME)


def _reasoning_msg(text: str):
    from a2a.types import a2a_pb2

    return a2a_pb2.Message(role=a2a_pb2.ROLE_AGENT, parts=[_reasoning_part(text)])


def _text_msg(text: str, *, role=None):
    from a2a.types import a2a_pb2

    return a2a_pb2.Message(role=role or a2a_pb2.ROLE_USER, parts=[a2a_pb2.Part(text=text)])


def _reasoning_text_of(msg) -> str:
    return msg.parts[0].data.struct_value.fields["text"].string_value


def test_coalesce_reasoning_history_merges_contiguous_runs():
    """Each contiguous run of all-reasoning agent Messages collapses to ONE
    Message with the concatenated text; everything else keeps its row and
    position, and separate runs stay separate."""
    from a2a.types import a2a_pb2

    from a2a_impl.stores import coalesce_reasoning_history

    task = a2a_pb2.Task(id="t", context_id="c")
    task.history.append(_text_msg("the question"))
    for w in ("one", " two", " three"):
        task.history.append(_reasoning_msg(w))
    task.history.append(_text_msg("tool status", role=a2a_pb2.ROLE_AGENT))  # breaks the run
    for w in (" four", " five"):
        task.history.append(_reasoning_msg(w))
    task.history.append(_text_msg("the answer", role=a2a_pb2.ROLE_AGENT))

    removed = coalesce_reasoning_history(task)

    assert removed == 3  # 5 reasoning rows → 2 (one per contiguous run)
    assert len(task.history) == 5
    assert task.history[0].parts[0].text == "the question"
    assert _reasoning_text_of(task.history[1]) == "one two three"
    assert task.history[2].parts[0].text == "tool status"
    assert _reasoning_text_of(task.history[3]) == " four five"
    assert task.history[4].parts[0].text == "the answer"
    # Idempotent: a second pass changes nothing (the TaskManager re-saves per event).
    assert coalesce_reasoning_history(task) == 0
    assert len(task.history) == 5


def test_coalesce_skips_mixed_part_and_user_messages():
    """A message mixing reasoning with other parts, or a non-agent message, is
    never merged — only pure reasoning frames coalesce."""
    from a2a.types import a2a_pb2

    from a2a_impl.stores import coalesce_reasoning_history

    mixed = a2a_pb2.Message(role=a2a_pb2.ROLE_AGENT, parts=[_reasoning_part("keep"), a2a_pb2.Part(text="me")])
    user_reasoning = a2a_pb2.Message(role=a2a_pb2.ROLE_USER, parts=[_reasoning_part("user-owned")])

    task = a2a_pb2.Task(id="t", context_id="c")
    task.history.append(mixed)
    task.history.append(user_reasoning)
    task.history.append(_reasoning_msg("a"))
    task.history.append(_reasoning_msg("b"))

    assert coalesce_reasoning_history(task) == 1
    assert len(task.history) == 3
    assert len(task.history[0].parts) == 2  # mixed message untouched
    assert task.history[1].role == a2a_pb2.ROLE_USER  # user message untouched
    assert _reasoning_text_of(task.history[2]) == "ab"


@pytest.mark.asyncio
async def test_reasoning_coalescing_store_persists_compact_history(tmp_path):
    """ReasoningCoalescingTaskStore.save collapses the flood before it hits
    sqlite, in place (the SDK TaskManager re-saves its one in-memory Task per
    event — compact history also kills the O(events × history) copy pressure).
    A fresh PLAIN store reads back the compact, text-complete history."""
    from a2a.types import a2a_pb2

    from a2a_impl.stores import ReasoningCoalescingTaskStore

    db = str(tmp_path / "a2a-tasks.db")
    ctx = _ctx()
    store = ReasoningCoalescingTaskStore(make_sqlite_engine(db))
    await store.initialize()

    task = a2a_pb2.Task(
        id="t-flood",
        context_id="c",
        status=a2a_pb2.TaskStatus(state=a2a_pb2.TASK_STATE_WORKING),
    )
    task.history.append(_text_msg("q"))
    for i in range(50):
        task.history.append(_reasoning_msg(f" w{i}"))

    await store.save(task, ctx)

    assert len(task.history) == 2  # in-place: the live task stays compact too

    fresh = DatabaseTaskStore(make_sqlite_engine(db))
    await fresh.initialize()
    got = await fresh.get("t-flood", ctx)
    assert got is not None
    assert len(got.history) == 2
    assert got.history[0].parts[0].text == "q"
    assert _reasoning_text_of(got.history[1]) == "".join(f" w{i}" for i in range(50))


def test_reasoning_mime_constant_matches_executor():
    """stores._REASONING_MIME is deliberately duplicated from the executor (to
    keep graph.* out of the store's import chain) — lock them together."""
    from a2a_impl import executor

    assert stores._REASONING_MIME == executor.REASONING_MIME


def test_conversation_list_and_sweep_share_retention_policy():
    from a2a_impl import conversation_policy
    from operator_api import chat_routes

    assert chat_routes._CONVERSATION_EXCLUDE_PREFIXES is conversation_policy.CONVERSATION_EXCLUDE_PREFIXES
    assert chat_routes._CONVERSATION_WINDOW_DAYS == stores.CONVERSATION_WINDOW_DAYS
    assert chat_routes.listed_outside_thread is stores.listed_outside_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("principal,human", [
    ("fleet-service", False), ("agent-device", False), ("federation", False),
    ("open/unknown", False), ("device", True), ("shared-operator-bearer", True),
])
async def test_private_partition_reopened_projections(tmp_path, principal, human):
    """Private turns cannot affect public text, ids, pagination or history (#5401)."""
    from a2a.types import a2a_pb2
    from sqlalchemy import text
    from google.protobuf.json_format import MessageToDict

    db = str(tmp_path / "partition.db")
    operator = ServerCallContext(state={"principal_kind": "device"})
    peer = ServerCallContext(state={"principal_kind": principal, "trust_tier": "federation" if principal == "federation" else "operator"})
    # Federation-owned original: both its requester and the operator can read it.
    owner = ServerCallContext(state={"trust_tier": "federation"})
    engine = make_sqlite_engine(db)
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    task = a2a_pb2.Task(id="public", context_id="chat-original", history=[_text_msg("public question")])
    await store.save(task, owner)
    await store.save_private(task, {"text": "PRIVATE-CANARY"}, operator)
    shell = a2a_pb2.Task(id="private-turn", context_id=task.context_id)
    # Save the private-only shell atomically; no public task is exposed first.
    await store.save_private(shell, {"text": "PRIVATE-CANARY"}, operator, public_visible=False)
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT history, artifacts, metadata, private_payload FROM tasks"))).all()
        assert all("PRIVATE-CANARY" not in str(row[:3]) for row in rows)
        assert all("PRIVATE-CANARY" in row.private_payload for row in rows)
    await engine.dispose()

    engine = make_sqlite_engine(db)
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    try:
        got = await store.get(task.id, peer)
        assert MessageToDict(got) == MessageToDict(task)
        assert await store.get(shell.id, peer) is None
        page = await store.list(a2a_pb2.ListTasksRequest(context_id=task.context_id, page_size=1), peer)
        assert [t.id for t in page.tasks] == [task.id]
        assert page.total_size == 1 and not page.next_page_token
        record = await store.get_record(task.id, peer)
        assert ("PRIVATE-CANARY" in str(record.private_payload)) is human
        history = await store.history_records(task.context_id, peer)
        assert ("PRIVATE-CANARY" in str(history)) is human
        assert [r.task.id for r in history] == ([task.id, shell.id] if human else [task.id])
        assert (await store.get_record(shell.id, peer) is not None) is human
        if not human:
            assert "private-turn" not in str(history)
            with pytest.raises(PermissionError):
                await store.save_private(task, {"text": "unauthorized"}, peer)
        # Public saves leave the private partition intact.
        await store.save(task, operator)
        assert await store.get(task.id, owner) == task
        assert (await store.get_record(task.id, operator)).private_payload == {"text": "PRIVATE-CANARY"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("column,value", [("private_version", 999), ("private_audience", "future-audience")])
async def test_private_partition_unknown_format_refuses_record(tmp_path, column, value):
    from a2a.types import a2a_pb2
    from sqlalchemy import text

    db = str(tmp_path / "partition.db")
    engine = make_sqlite_engine(db)
    operator = ServerCallContext(state={"principal_kind": "shared-operator-bearer"})
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    task = a2a_pb2.Task(id="protected", context_id="chat-original", history=[_text_msg("public")])
    await store.save_private(task, {"text": "PRIVATE-CANARY"}, operator)
    async with engine.begin() as conn:
        await conn.execute(text(f"UPDATE tasks SET {column}=:value"), {"value": value})
    await engine.dispose()
    engine = make_sqlite_engine(db)
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    try:
        for ctx in (operator, _ctx()):
            assert await store.get(task.id, ctx) is None
            assert await store.get_record(task.id, ctx) is None
            assert not (await store.list(a2a_pb2.ListTasksRequest(), ctx)).total_size
            assert await store.history_records(task.context_id, ctx) == []
            with pytest.raises(PermissionError):
                await store.save(task, ctx)
        with pytest.raises(PermissionError):
            await store.save_private(task, {"text": "replacement"}, operator)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_private_partition_delete_and_incomplete_chat_delete(tmp_path, monkeypatch):
    from a2a.types import a2a_pb2
    from sqlalchemy import text
    from operator_api.chat_routes import _ensure_chat_tombstones, _conversation_index
    from runtime.state import STATE
    from server.chat_rehydrate import recovered_messages
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import UTC, datetime

    db = str(tmp_path / "partition.db")
    engine = make_sqlite_engine(db)
    ctx = ServerCallContext(state={"principal_kind": "device"})
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    task = a2a_pb2.Task(id="protected", context_id="outside-original", history=[_text_msg("public")],
                        status=a2a_pb2.TaskStatus(state=a2a_pb2.TASK_STATE_COMPLETED))
    await store.save_private(task, {"text": "PRIVATE-CANARY"}, ctx)
    shell = a2a_pb2.Task(id="private-turn", context_id=task.context_id)
    await store.save_private(shell, {"text": "PRIVATE-CANARY"}, ctx, public_visible=False)
    # Direct SQL conversation counts and checkpoint recovery use the same projection.
    summaries, _ = await _conversation_index(engine, before=None, cutoff=None, pool_cap=10)
    assert len(summaries) == 1 and summaries[0].turn_count == 1
    monkeypatch.setattr(STATE, "a2a_task_engine", engine)
    monkeypatch.setattr(STATE, "graph", SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(values={}, config={}))))
    monkeypatch.setattr(STATE, "history_store", None)
    recovered = await recovered_messages({"configurable": {"thread_id": task.context_id}}, task.context_id)
    assert [m.content for m in recovered] == ["public"]
    from fastapi import FastAPI
    from operator_api.chat_routes import register_chat_routes

    app = FastAPI()
    register_chat_routes(app, ui="none")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/chat/sessions/{task.context_id}/turns")
    assert response.status_code == 200
    assert [turn["task_id"] for turn in response.json()["turns"]] == [task.id]
    assert "PRIVATE-CANARY" not in response.text and "private-turn" not in response.text
    await store.delete(shell.id, ctx)
    async with engine.begin() as conn:
        assert not (await conn.execute(text("SELECT * FROM tasks WHERE id='private-turn'"))).first()
        tombstones = await _ensure_chat_tombstones(conn)
        await conn.execute(tombstones.insert().values(context_id=task.context_id, deleted_at=datetime.now(UTC)))
    await engine.dispose()
    engine = make_sqlite_engine(db)
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    try:
        assert await store.get_record(task.id, ctx) is None
        assert await store.get(task.id, ctx) is None
        assert not (await store.list(a2a_pb2.ListTasksRequest(context_id=task.context_id), ctx)).total_size
        assert await store.history_records(task.context_id, ctx) == []
        with pytest.raises(PermissionError):
            await store.save(task, ctx)
        with pytest.raises(PermissionError):
            await store.save_private(task, {"text": "restored"}, ctx)
        with pytest.raises(PermissionError):
            await store.save_private(shell, {"text": "restored"}, ctx, public_visible=False)
        await store.delete(task.id, ctx)
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT count(*) FROM tasks"))).scalar() == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_private_partition_additive_schema_and_visibility_guard(tmp_path):
    from a2a.types import a2a_pb2
    from sqlalchemy import text

    db = str(tmp_path / "upgrade.db")
    engine = make_sqlite_engine(db)
    ctx = ServerCallContext(state={"principal_kind": "device"})
    legacy = DatabaseTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    task = a2a_pb2.Task(id="old", context_id="original", history=[_text_msg("unchanged")])
    await legacy.save(task, ctx)
    await engine.dispose()
    engine = make_sqlite_engine(db)
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    try:
        assert await store.get(task.id, ctx) == task
        async with engine.connect() as conn:
            row = (await conn.execute(text("SELECT private_version, private_payload FROM tasks"))).one()
            assert tuple(row) == (None, None)
        replacement = a2a_pb2.Task(id=task.id, context_id=task.context_id)
        with pytest.raises(PermissionError, match="visibility"):
            await store.save_private(replacement, {"text": "PRIVATE-CANARY"}, ctx, public_visible=False)
        peer = ServerCallContext(state={"principal_kind": "fleet-service"})
        assert await store.get(task.id, peer) == task
        assert (await store.get_record(task.id, ctx)).private_payload is None
        # Adding a private partition while keeping the public projection is supported.
        await store.save_private(task, {"text": "PRIVATE-CANARY"}, ctx)
        assert await store.get(task.id, peer) == task
        shell = a2a_pb2.Task(id="hidden", context_id=task.context_id)
        await store.save_private(shell, {"text": "PRIVATE-CANARY"}, ctx, public_visible=False)
        with pytest.raises(PermissionError):
            await store.save(shell, ctx)
        with pytest.raises(PermissionError):
            await store.save_private(shell, {}, ctx, public_visible=True)
        assert (await store.get_record(shell.id, ctx)).private_payload == {"text": "PRIVATE-CANARY"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_context", [None, "chat-gone", "chat-live"])
async def test_ordinary_save_after_chat_deletion_persists_final_state(tmp_path, initial_context):
    from a2a.types import a2a_pb2
    from datetime import UTC, datetime
    from operator_api.chat_routes import _ensure_chat_tombstones

    db = str(tmp_path / "deleted-chat.db")
    engine = make_sqlite_engine(db)
    ctx = ServerCallContext()
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    task = a2a_pb2.Task(id="detached", context_id=initial_context or "chat-gone")
    await store.initialize()
    if initial_context is not None:
        await store.save(task, ctx)
    async with engine.begin() as conn:
        tombstones = await _ensure_chat_tombstones(conn)
        await conn.execute(tombstones.insert().values(context_id="chat-gone", deleted_at=datetime.now(UTC)))
    await engine.dispose()
    engine = make_sqlite_engine(db)
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    try:
        task.context_id = "chat-gone"
        task.status.state = a2a_pb2.TASK_STATE_COMPLETED
        task.history.append(_text_msg("final result"))
        await store.save(task, ctx)
        # Ordinary records retain SDK read behavior after chat deletion.
        raw = DatabaseTaskStore(engine, owner_resolver=stores.resolve_task_owner)
        assert await raw.get(task.id, ctx) == task
        assert await store.get(task.id, ctx) == task
        page = await store.list(a2a_pb2.ListTasksRequest(context_id=task.context_id), ctx)
        assert list(page.tasks) == [task]
        assert page.total_size == 1
        records = await store.history_records(task.context_id, ctx)
        assert [record.task for record in records] == [task]
        assert records[0].private_payload is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("principal,human", [
    ("shared-operator-bearer", True), ("device", True),
    ("fleet-service", False), ("agent-device", False), ("federation", False),
])
async def test_private_task_owner_survives_restart_and_pagination(tmp_path, principal, human):
    from a2a.types import a2a_pb2
    from sqlalchemy import text

    operator = ServerCallContext(state={"principal_kind": "shared-operator-bearer"})
    caller = ServerCallContext(state={
        "principal_kind": principal,
        "trust_tier": "federation" if principal == "federation" else "operator",
    })
    engine = make_sqlite_engine(str(tmp_path / "owners.db"))
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    private = a2a_pb2.Task(id="private", context_id="c", history=[_text_msg("private-input:ref")])
    await store.save(private, operator)
    ordinary = a2a_pb2.Task(id="ordinary", context_id="c")
    await store.save(ordinary, operator)
    # Later saves without the opening history must retain the private owner.
    private.ClearField("history")
    await store.save(private, operator)
    await engine.dispose()
    engine = make_sqlite_engine(str(tmp_path / "owners.db"))
    store = stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner)
    try:
        assert (await store.get(private.id, caller) is not None) is human
        page = await store.list(a2a_pb2.ListTasksRequest(context_id="c", page_size=1), caller)
        assert page.total_size == (2 if human else 0 if principal == "federation" else 1)
        ids = {task.id for task in page.tasks}
        while page.next_page_token:
            page = await store.list(a2a_pb2.ListTasksRequest(
                context_id="c", page_size=1, page_token=page.next_page_token,
            ), caller)
            ids.update(task.id for task in page.tasks)
        assert (private.id in ids) is human
        assert (ordinary.id in ids) is (principal != "federation")
        scoped = await store.list_owner_scoped(a2a_pb2.ListTasksRequest(context_id="c"), caller)
        assert {task.id for task in scoped.tasks} == ({private.id} if human else set())
        # Settlement uses the saved turn's partition, not the private-resume filter:
        # ordinary turns must still settle siblings without touching private pauses.
        for turn, expected in (
            (ordinary, {ordinary.id} if principal != "federation" else set()),
            (private, {private.id} if human else set()),
        ):
            siblings = await store.list_sibling_tasks(
                a2a_pb2.ListTasksRequest(context_id="c"), caller, turn.id,
            )
            assert {task.id for task in siblings.tasks} == expected
            pending = await store.list_sibling_tasks(
                a2a_pb2.ListTasksRequest(context_id="c"), caller, "not-yet-saved",
                private=turn.id == private.id,
            )
            assert {task.id for task in pending.tasks} == expected
        if not human:
            with pytest.raises(PermissionError):
                await store.save(private, caller)
        async with engine.connect() as conn:
            owners = dict((await conn.execute(text("SELECT id, owner FROM tasks"))).all())
            from sqlalchemy import select

            public_ids = (await conn.execute(select(store.task_model.id).where(
                await stores.task_public_filter(conn),
            ))).scalars().all()
            # Internal SQL readers (console history, session state and origin) must
            # retain human-owned turns; request-scoped reads still exclude peers.
            assert set(public_ids) == {ordinary.id, private.id}
            caller_ids = (await conn.execute(select(store.task_model.id).where(
                await stores.task_public_filter(conn, context=caller),
            ))).scalars().all()
            assert set(caller_ids) == ({ordinary.id, private.id} if human else {ordinary.id})
        # Ownership bookkeeping must see the human-owned starter too, otherwise a
        # federation caller can continue a private operator conversation.
        federation = ServerCallContext(state={"trust_tier": "federation", "principal_kind": "federation"})
        assert await store.context_foreign("c", federation)
        assert await store.get(private.id, None) is None
        assert owners == {"ordinary": stores.OPERATOR_OWNER, "private": stores.HUMAN_OPERATOR_OWNER}
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_sqlite_write_lock_cancellation_does_not_leak(tmp_path):
    """A cancelled writer waiting for the SQLite lock must not keep it held (#5990)."""
    import asyncio
    from contextlib import suppress

    engine = make_sqlite_engine(str(tmp_path / "cancel-lock.db"))
    await stores.ReasoningCoalescingTaskStore(engine, owner_resolver=stores.resolve_task_owner).initialize()
    lock = stores.file_lock(tmp_path / "cancel-lock.db")
    entered = asyncio.Event()

    async def wait_for_lock():
        async with stores._sqlite_write_lock(engine):
            entered.set()

    assert lock.acquire(blocking=False)
    waiter = asyncio.create_task(wait_for_lock())
    await asyncio.sleep(0.05)
    waiter.cancel()
    with suppress(asyncio.CancelledError):
        await waiter
    lock.release()
    await asyncio.sleep(0.05)
    try:
        assert not entered.is_set()
        assert lock.acquire(blocking=False), "cancelled waiter leaked the SQLite write lock"
        lock.release()
    finally:
        await engine.dispose()
