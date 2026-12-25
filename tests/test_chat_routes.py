"""Chat / goal / health / OpenAI-compat routes (ADR 0023 phase 3 extraction)."""

import json
import re
import sqlite3
import time
from types import SimpleNamespace

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.platform_sensitive


def _client(monkeypatch, *, graph=object(), goal=None, chat_reply=None, seen=None):
    import operator_api.chat_routes as cr
    import runtime.state as rs

    # The ADR 0130 S2 state fields ride the session routes; the autouse
    # `_reset_session_state` fixture in conftest clears `server.session_state`'s process
    # globals around every test, so an earlier test file cannot leak a `last_change_seq`
    # into the exact-body asserts below.

    async def _fake_chat(
        message, session_id, *, model=None, incognito=False, hitl_resume=False, images=None, origin="local", **_kw
    ):
        # `origin` names the calling surface for the turn's telemetry row (#3000) —
        # captured here so a test can assert each route tags its own turns.
        if seen is not None:
            seen["origin"] = origin
        suffix = f"@{model}" if model else ""
        return chat_reply or [{"role": "assistant", "content": f"echo:{message}{suffix}"}]

    monkeypatch.setattr(cr, "chat", _fake_chat)
    monkeypatch.setattr(cr, "agent_name", lambda: "protoagent")
    monkeypatch.setattr(rs.STATE, "graph", graph, raising=False)
    monkeypatch.setattr(rs.STATE, "goal_controller", goal, raising=False)
    monkeypatch.setattr(rs.STATE, "graph_config", None, raising=False)
    app = FastAPI()
    cr.register_chat_routes(app, ui="none")
    return TestClient(app)


def test_api_chat_joins_assistant_parts(monkeypatch):
    c = _client(monkeypatch)
    body = c.post("/api/chat", json={"message": "hi"}).json()
    assert body["response"] == "echo:hi"


def test_api_chat_mints_unique_session_id_when_omitted(monkeypatch):
    # ADR 0069 D4: an omitted/blank session_id must NOT pool callers into a
    # shared "api-default" thread + memory file — each call mints a unique id
    # and the response echoes it so the caller can continue the session.
    import operator_api.chat_routes as cr

    seen: list[str] = []

    async def _fake_chat(message, session_id, *, model=None, incognito=False, hitl_resume=False, images=None, **_kw):
        seen.append(session_id)
        return [{"role": "assistant", "content": "ok"}]

    c = _client(monkeypatch)
    monkeypatch.setattr(cr, "chat", _fake_chat)

    b1 = c.post("/api/chat", json={"message": "hi"}).json()
    b2 = c.post("/api/chat", json={"message": "hi", "session_id": "  "}).json()
    for body in (b1, b2):
        assert re.fullmatch(r"api-\d{13,}-[a-z0-9]{6}", body["session_id"])
    assert b1["session_id"] != b2["session_id"]
    assert seen == [b1["session_id"], b2["session_id"]]  # minted id reached chat()


def test_api_chat_echoes_explicit_session_id(monkeypatch):
    c = _client(monkeypatch)
    body = c.post("/api/chat", json={"message": "hi", "session_id": "tab-1"}).json()
    assert body["session_id"] == "tab-1"
    assert body["response"] == "echo:hi"


def test_api_chat_threads_per_tab_model(monkeypatch):
    c = _client(monkeypatch)
    body = c.post("/api/chat", json={"message": "hi", "model": "protolabs/fast"}).json()
    assert body["response"] == "echo:hi@protolabs/fast"  # model reached chat()


def test_api_chat_passes_incognito_flag(monkeypatch):
    # ADR 0069 D3b: `incognito` rides the request body into chat() (default
    # False — existing callers unaffected).
    import operator_api.chat_routes as cr

    seen: list[bool] = []

    async def _fake_chat(message, session_id, *, model=None, incognito=False, hitl_resume=False, images=None, **_kw):
        seen.append(incognito)
        return [{"role": "assistant", "content": "ok"}]

    c = _client(monkeypatch)
    monkeypatch.setattr(cr, "chat", _fake_chat)

    c.post("/api/chat", json={"message": "hi"})
    c.post("/api/chat", json={"message": "hi", "incognito": True})
    assert seen == [False, True]


def test_openai_completion_honors_model_override(monkeypatch):
    c = _client(monkeypatch)
    # A real (non-agent) model id is forwarded as a per-request override.
    comp = c.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "yo"}], "model": "protolabs/fast"},
    ).json()
    assert comp["choices"][0]["message"]["content"] == "echo:yo@protolabs/fast"
    # The agent's own advertised id means "use the configured default" (no override).
    comp2 = c.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "yo"}], "model": "protoagent"},
    ).json()
    assert comp2["choices"][0]["message"]["content"] == "echo:yo"


def _sse_data(text):
    """Parse an SSE body into its JSON `data:` frames (dropping the `[DONE]` sentinel)."""
    out = []
    for line in text.splitlines():
        if line.startswith("data: ") and not line.strip().endswith("[DONE]"):
            out.append(json.loads(line[len("data: ") :]))
    return out


def test_openai_completion_reports_real_usage(monkeypatch):
    # ADR 0075 D4: /v1 usage is no longer stubbed — it reflects the turn's token accounting
    # attached by server.chat (summed over lead + goal continuations + subagents).
    reply = [
        {
            "role": "assistant",
            "content": "hi",
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }
    ]
    c = _client(monkeypatch, chat_reply=reply)
    body = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]}).json()
    assert body["usage"] == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}


def test_openai_completion_rejects_malformed_messages_with_an_openai_400(monkeypatch):
    # #3929: no user message used to come back as a 200 `[{"error": …}, 400]` (a
    # Flask-style tuple FastAPI serialised as-is); a non-list `messages` raised
    # AttributeError → plain 500. Both are OpenAI-shaped 400s now, and no turn runs.
    seen: dict = {}
    c = _client(monkeypatch, seen=seen)
    for payload in (
        {"messages": [{"role": "system", "content": "be terse"}]},  # no user message
        {"messages": []},
        {"messages": "hi"},  # not a list
        {"messages": {"role": "user", "content": "hi"}},
        {"messages": ["hi"]},  # entries aren't objects
    ):
        resp = c.post("/v1/chat/completions", json=payload)
        assert resp.status_code == 400, payload
        err = resp.json()["error"]
        assert err["type"] == "invalid_request_error" and err["param"] == "messages" and err["message"], payload
    assert "origin" not in seen  # rejected before a turn was started


def test_openai_completion_usage_defaults_to_zero(monkeypatch):
    # A short-circuit / older reply carries no usage → zeros, as before (no crash).
    c = _client(monkeypatch)
    body = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]}).json()
    assert body["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_openai_streaming_usage_only_when_opted_in(monkeypatch):
    reply = [
        {"role": "assistant", "content": "hi", "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}
    ]

    # stream_options.include_usage → a final chunk with empty choices carrying usage.
    c = _client(monkeypatch, chat_reply=reply)
    r = c.post(
        "/v1/chat/completions",
        json={
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
    )
    frames = _sse_data(r.text)
    usage_frames = [f for f in frames if "usage" in f]
    assert usage_frames and usage_frames[-1]["usage"] == {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
    assert usage_frames[-1]["choices"] == []

    # Default (no opt-in) → OpenAI omits usage from the stream.
    c2 = _client(monkeypatch, chat_reply=reply)
    r2 = c2.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert not any("usage" in f for f in _sse_data(r2.text))


def test_openai_completion_accepts_multimodal_content_list(monkeypatch):
    # #1943: OpenAI-format multimodal content (a list of text/image_url parts) must
    # not crash — text parts reach chat() as the prompt, image parts as `images`.
    import operator_api.chat_routes as cr

    seen: list[tuple] = []

    async def _fake_chat(message, session_id, *, model=None, incognito=False, hitl_resume=False, images=None, **_kw):
        seen.append((message, images))
        return [{"role": "assistant", "content": "a red square"}]

    c = _client(monkeypatch)
    monkeypatch.setattr(cr, "chat", _fake_chat)

    data_uri = "data:image/png;base64,iVBORw0KGgo="
    body = c.post(
        "/v1/chat/completions",
        json={
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe image 1"},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ]
        },
    ).json()
    assert body["choices"][0]["message"]["content"] == "a red square"
    assert seen == [("describe image 1", [("image/png", data_uri)])]


def test_openai_completion_string_content_forwards_no_images(monkeypatch):
    # Plain string content keeps the exact pre-#1943 contract: prompt as-is, images=None.
    import operator_api.chat_routes as cr

    seen: list[tuple] = []

    async def _fake_chat(message, session_id, *, model=None, incognito=False, hitl_resume=False, images=None, **_kw):
        seen.append((message, images))
        return [{"role": "assistant", "content": "ok"}]

    c = _client(monkeypatch)
    monkeypatch.setattr(cr, "chat", _fake_chat)
    c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})
    assert seen == [("hi", None)]


def test_split_openai_content_shapes():
    # The splitter tolerates every OpenAI content shape: str, text-only list,
    # mixed parts, remote (non-data:) image URLs, and junk parts.
    from operator_api.chat_routes import _split_openai_content

    assert _split_openai_content("plain") == ("plain", [])
    assert _split_openai_content([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == ("a\nb", [])
    text, images = _split_openai_content(
        [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA="}},
            {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
            {"type": "image_url", "image_url": {}},  # no url → skipped
            "junk",  # non-dict part → skipped
        ]
    )
    assert text == "look"
    assert images == [("image/jpeg", "data:image/jpeg;base64,AAA="), ("", "https://example.com/x.png")]
    # None / unknown shapes degrade to empty rather than crashing.
    assert _split_openai_content(None) == ("", [])


def test_delete_session_harvest_is_opt_in(monkeypatch):
    # Deleting a chat must NOT silently copy it into the knowledge base: the
    # route defaults harvest=False and forwards the dialog checkbox explicitly.
    # Both a2a: and chat: prefixes are retired; only a2a: is harvested.
    import operator_api.chat_routes as cr

    calls: list[tuple] = []

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        calls.append((thread_id, harvest, cascade))
        return "chunk-1" if harvest else None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    c = _client(monkeypatch)

    body = c.delete("/api/chat/sessions/s1").json()
    assert body == {"deleted": True, "harvested": False, "forgotten": 0}
    body = c.delete("/api/chat/sessions/s2?harvest=true").json()
    assert body == {"deleted": True, "harvested": True, "forgotten": 0}
    assert calls == [
        ("a2a:s1", False, True),
        ("chat:s1", False, True),
        ("a2a:s2", True, True),
        ("chat:s2", False, True),
    ]


def _uuid6(ts: float) -> str:
    """A UUIDv6 checkpoint id dated ``ts`` (what LangGraph's sqlite saver writes)."""
    import uuid

    g = int((ts + 12219292800) * 1e7)
    hex_ = f"{g >> 12:012x}6{g & 0xFFF:03x}"
    return f"{hex_[:8]}-{hex_[8:12]}-{hex_[12:16]}-8000-{uuid.uuid4().hex[:12]}"


def _forget_fixture(monkeypatch, tmp_path, *, retire=None):
    """A real KnowledgeStore holding a chat's memory: an archive, a harvested summary and a
    fact — plus another chat's fact that must never be touched. ``retire`` replaces the
    retirement (default: a harvest that re-derives the SAME fact and a fresh summary, the
    way ``harvest_thread`` does against whatever the store still shows)."""
    import operator_api.chat_routes as cr
    import runtime.state as rs
    from graph.memory_facts import consolidate_and_store as _store_facts
    from knowledge.store import KnowledgeStore

    store = KnowledgeStore(tmp_path / "kb.db")
    store.add_chunk("archived turns", domain="conversation", namespace="chat-archive:s1", source="a2a:s1")
    store.add_chunk("old summary", domain="conversation", source="a2a:s1", source_type="harvest")
    _store_facts(store, ["The user's favourite colour is teal."], source="a2a:s1")
    _store_facts(store, ["The user lives in Lisbon."], source="a2a:other")
    calls: list[tuple] = []

    # A real checkpoint file: the chat's thread has history from before any delete began.
    # Retirement deletes it; the route settles a failed retirement by checkpoint age.
    from graph.checkpoint_prune import delete_thread

    ck = str(tmp_path / "checkpoints.db")
    conn = sqlite3.connect(ck)
    conn.execute("CREATE TABLE checkpoints (thread_id TEXT, checkpoint_id TEXT)")
    conn.execute("CREATE TABLE writes (thread_id TEXT)")
    conn.execute("INSERT INTO checkpoints VALUES ('a2a:s1', ?)", (_uuid6(time.time() - 3600),))
    conn.commit()
    conn.close()
    monkeypatch.setattr(rs.STATE, "checkpoint_path", ck, raising=False)

    retired: set[str] = set()

    async def _harvesting_retire(thread_id, *, harvest=None, cascade=True):
        calls.append((thread_id, harvest))
        first = thread_id not in retired
        retired.add(thread_id)  # its checkpoints are gone: a later harvest finds nothing
        delete_thread(ck, thread_id, cascade=cascade)
        if harvest and first:
            store.add_chunk("fresh summary", domain="conversation", source=thread_id, source_type="harvest")
            # Dedupes against what the store SHOWS — so it only writes the fact if the
            # chat's own earlier copy is hidden (the #3957 review's lost-fact bug).
            _store_facts(store, ["The user's favourite colour is teal."], source=thread_id)
        return "chunk" if harvest else None

    monkeypatch.setattr(cr, "_retire_thread", retire or _harvesting_retire)
    c = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "knowledge_store", store, raising=False)
    monkeypatch.setattr(rs.STATE, "thread_id_resolver", None, raising=False)
    return c, store, calls


def _contents(store):
    return sorted(ch.content for ch in store.list_chunks(limit=500, include_invalidated=True))


def test_delete_session_forget_is_opt_in(monkeypatch, tmp_path):
    c, store, calls = _forget_fixture(monkeypatch, tmp_path)
    before = _contents(store)

    assert c.delete("/api/chat/sessions/s1").json() == {"deleted": True, "harvested": False, "forgotten": 0}
    assert _contents(store) == before  # nothing forgotten unless asked


def test_delete_session_forget_with_harvest_keeps_exactly_what_the_harvest_produced(monkeypatch, tmp_path):
    """#3957 review: the harvest used to dedupe its facts against the chat's own older rows,
    which the forget then deleted — so a re-derived fact vanished. Now the chat's rows are
    hidden before retirement and deleted after it, and the harvest writes afresh."""
    c, store, calls = _forget_fixture(monkeypatch, tmp_path)

    body = c.delete("/api/chat/sessions/s1?forget=true&harvest=true").json()

    assert body == {"deleted": True, "harvested": True, "forgotten": 3}
    assert calls == [("a2a:s1", True), ("chat:s1", False)]
    assert _contents(store) == sorted(
        ["fresh summary", "The user's favourite colour is teal.", "The user lives in Lisbon."]
    )
    (fact,) = [ch for ch in store.list_chunks(limit=500) if "teal" in ch.content]
    assert fact.source == "a2a:s1" and fact.invalidated_at is None


def test_delete_session_retirement_failure_forgets_nothing(monkeypatch, tmp_path):
    import pytest

    async def _boom(thread_id, *, harvest=None, cascade=True):
        raise OSError("checkpoint db locked")

    c, store, _ = _forget_fixture(monkeypatch, tmp_path, retire=_boom)
    visible = sorted(ch.content for ch in store.list_chunks(limit=500))

    with pytest.raises(OSError, match="checkpoint db locked"):
        c.delete("/api/chat/sessions/s1?forget=true&harvest=true")

    assert sorted(ch.content for ch in store.list_chunks(limit=500)) == visible  # un-hidden, all of it


def test_delete_session_forget_retry_keeps_the_first_attempts_harvest(monkeypatch, tmp_path):
    """#3957 review: a forget that failed AFTER retirement was retried with a fresh cutoff
    and deleted the summary the first attempt had harvested. A retry now finishes the
    earlier attempt's forget and hides nothing new."""
    import pytest

    c, store, calls = _forget_fixture(monkeypatch, tmp_path)
    real_finish = store.delete_forget_pending
    state = {"fail": True}

    def _flaky_finish(marker):
        if state.pop("fail", False):
            raise RuntimeError("store locked")
        return real_finish(marker)

    store.delete_forget_pending = _flaky_finish
    with pytest.raises(RuntimeError, match="store locked"):
        c.delete("/api/chat/sessions/s1?forget=true&harvest=true")
    # The chat's old rows stay hidden meanwhile — out of recall, not yet gone.
    assert "old summary" not in [ch.content for ch in store.list_chunks(limit=500)]

    calls.clear()
    body = c.delete("/api/chat/sessions/s1?forget=true&harvest=true").json()  # the retry

    assert body["forgotten"] == 3
    assert _contents(store) == sorted(
        ["fresh summary", "The user's favourite colour is teal.", "The user lives in Lisbon."]
    )


def test_delete_session_forget_failure_fails_the_delete(monkeypatch, tmp_path):
    """Phase 1 (hiding the chat's rows) failing must fail the delete cleanly: nothing is
    retired and nothing is forgotten, so the console keeps the tab and the operator can
    retry."""
    import pytest

    retired: list[str] = []

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        retired.append(thread_id)

    c, store, _ = _forget_fixture(monkeypatch, tmp_path, retire=_fake_retire)
    before = sorted((ch.content, ch.invalidated_at) for ch in store.list_chunks(limit=500, include_invalidated=True))

    def _locked(*_a, **_k):
        raise RuntimeError("store locked")

    store.mark_forget_pending = _locked
    with pytest.raises(RuntimeError, match="store locked"):
        c.delete("/api/chat/sessions/s1?forget=true&harvest=true")

    assert retired == []
    after = sorted((ch.content, ch.invalidated_at) for ch in store.list_chunks(limit=500, include_invalidated=True))
    assert after == before


def test_delete_session_double_failure_retry_keeps_the_harvest(monkeypatch, tmp_path):
    """CodeRabbit (chat_routes): attempt 1 retires (and harvests) but its final delete
    fails; the retry resumes the marker and its retirement fails too. A resumed marker
    doesn't prove retirement is incomplete — restoring there let attempt 3 hide and delete
    attempt 1's harvest. The route now restores only when a checkpoint predates the hide."""
    import pytest

    c, store, calls = _forget_fixture(monkeypatch, tmp_path)
    import operator_api.chat_routes as cr

    real_retire = cr._retire_thread
    real_finish = store.delete_forget_pending
    fail = {"finish": True, "retire": False}

    def _flaky_finish(marker):
        if fail.pop("finish", False):
            raise RuntimeError("store locked")
        return real_finish(marker)

    async def _flaky_retire(thread_id, **kw):
        if fail.get("retire"):
            raise OSError("checkpoint db locked")
        return await real_retire(thread_id, **kw)

    store.delete_forget_pending = _flaky_finish
    monkeypatch.setattr(cr, "_retire_thread", _flaky_retire)

    with pytest.raises(RuntimeError, match="store locked"):  # attempt 1: finish fails
        c.delete("/api/chat/sessions/s1?forget=true&harvest=true")
    fail["retire"] = True
    with pytest.raises(OSError, match="checkpoint db locked"):  # attempt 2: retirement fails
        c.delete("/api/chat/sessions/s1?forget=true&harvest=true")
    # Retirement HAD completed (attempt 1): the old rows stay hidden, not restored.
    assert "old summary" not in [ch.content for ch in store.list_chunks(limit=500)]
    fail["retire"] = False
    c.delete("/api/chat/sessions/s1?forget=true&harvest=true")  # attempt 3

    assert _contents(store) == sorted(
        ["fresh summary", "The user's favourite colour is teal.", "The user lives in Lisbon."]
    )


def test_delete_session_resumed_marker_with_incomplete_retirement_still_restores(monkeypatch, tmp_path):
    """The other half of the rule: a marker resumed by a retry whose retirement never got
    as far as the checkpoints is restored — the chat is still there, so is its memory."""
    import pytest

    async def _boom(thread_id, *, harvest=None, cascade=True):
        raise OSError("checkpoint db locked")

    c, store, _ = _forget_fixture(monkeypatch, tmp_path, retire=_boom)
    visible = sorted(ch.content for ch in store.list_chunks(limit=500))
    real_restore = store.restore_forget_pending
    state = {"fail": True}

    def _flaky_restore(marker):
        if state.pop("fail", False):
            raise RuntimeError("store locked")
        return real_restore(marker)

    store.restore_forget_pending = _flaky_restore
    with pytest.raises(OSError):  # attempt 1: retirement fails, and so does the restore
        c.delete("/api/chat/sessions/s1?forget=true")
    assert store.forget_pending_markers()  # the marker survived
    with pytest.raises(OSError):  # attempt 2 resumes it; retirement fails again
        c.delete("/api/chat/sessions/s1?forget=true")

    assert sorted(ch.content for ch in store.list_chunks(limit=500)) == visible
    assert store.forget_pending_markers() == {}


def test_delete_session_forget_falls_back_to_one_step_for_a_plain_store(monkeypatch):
    """A store that can't hide rows (a plugin backend) gets the one-step delete — after
    retirement, so a failed retirement still forgets nothing."""
    import graph.conversation_harvest as ch
    import operator_api.chat_routes as cr
    import runtime.state as rs

    order: list[tuple] = []

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        order.append(("retire", thread_id))

    def _fake_forget(knowledge_store, session_id, thread_ids):
        order.append(("forget", session_id, list(thread_ids)))
        return 5

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    monkeypatch.setattr(ch, "forget_conversation_memory", _fake_forget)
    c = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "knowledge_store", object(), raising=False)
    monkeypatch.setattr(rs.STATE, "thread_id_resolver", None, raising=False)

    assert c.delete("/api/chat/sessions/s2?forget=true").json()["forgotten"] == 5
    # Thread ids deduped: the default resolver answers `a2a:s2` again.
    assert order == [("retire", "a2a:s2"), ("retire", "chat:s2"), ("forget", "s2", ["a2a:s2", "chat:s2"])]


def _seeded_task_engine(tmp_path, name, rows):
    """A real SQLite A2A task store holding ``rows`` ({id, context_id, state, at})."""
    import asyncio

    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/{name}.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for row in rows:
                await conn.execute(
                    TaskModel.__table__.insert(),
                    {
                        "id": row["id"],
                        "context_id": row["context_id"],
                        "kind": "task",
                        "status": {"state": row["state"]},
                        "artifacts": [],
                        "history": [],
                        "last_updated": row["at"],
                    },
                )

    asyncio.run(_seed())
    return engine


def _tombstoned_ids(engine) -> list[str]:
    import asyncio

    import operator_api.chat_routes as cr
    from sqlalchemy import select

    async def _read():
        async with engine.begin() as conn:
            table = await cr._ensure_chat_tombstones(conn)
            return [r[0] for r in (await conn.execute(select(table.c.context_id))).fetchall()]

    return asyncio.run(_read())


def test_delete_session_retire_false_records_no_tombstone(monkeypatch, tmp_path):
    """`retire=false` is clear-but-keep-tab: today's durable turns go, but NO tombstone is
    written — the tab stays live, so its next turn must reappear in discovery. The default
    (`retire=true`) is the one that records durable retirement."""
    from datetime import datetime, timezone

    import operator_api.chat_routes as cr
    import runtime.state as rs

    at = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    engine = _seeded_task_engine(
        tmp_path,
        "retire-false",
        [
            {"id": "t-keep", "context_id": "chat-keep", "state": "TASK_STATE_COMPLETED", "at": at},
            {"id": "t-gone", "context_id": "chat-gone", "state": "TASK_STATE_COMPLETED", "at": at},
        ],
    )

    async def _fake_retire(_thread_id, *, harvest=False, cascade=True):
        return None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    assert client.delete("/api/chat/sessions/chat-keep?retire=false").json()["deleted"] is True
    assert _tombstoned_ids(engine) == []  # cleared, NOT retired
    assert client.get("/api/chat/sessions/chat-keep/turns").json()["turns"] == []  # history wiped

    assert client.delete("/api/chat/sessions/chat-gone").json()["deleted"] is True
    assert _tombstoned_ids(engine) == ["chat-gone"]  # the default does retire


def test_session_summary_route_reports_known_unknown_and_deleted(monkeypatch, tmp_path):
    """GET /api/chat/sessions/{id} (the Zed shim's busy poll): a known session reports its
    turn count, newest update and newest state; an unknown id and a tombstoned one are 404
    ``not_found``; a turn running on a session with no stored rows yet still reports it,
    ``active: true``."""
    from datetime import datetime, timezone

    import operator_api.chat_routes as cr
    import runtime.state as rs
    from runtime import turn_activity

    early = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    late = datetime(2026, 9, 1, 12, 5, tzinfo=timezone.utc)
    engine = _seeded_task_engine(
        tmp_path,
        "summary",
        [
            {"id": "t1", "context_id": "chat-sum", "state": "TASK_STATE_COMPLETED", "at": early},
            {"id": "t2", "context_id": "chat-sum", "state": "TASK_STATE_INPUT_REQUIRED", "at": late},
            {"id": "t3", "context_id": "chat-del", "state": "TASK_STATE_COMPLETED", "at": early},
        ],
    )

    async def _fake_retire(_thread_id, *, harvest=False, cascade=True):
        return None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    body = client.get("/api/chat/sessions/chat-sum").json()
    assert body["session_id"] == "chat-sum"
    assert body["active"] is False
    assert body["turn_count"] == 2
    assert body["last_state"] == "TASK_STATE_INPUT_REQUIRED"  # the NEWEST turn's state
    assert body["last_updated"].startswith("2026-09-01T12:05")

    missing = client.get("/api/chat/sessions/chat-never")
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "not_found"

    assert client.delete("/api/chat/sessions/chat-del").json()["deleted"] is True
    gone = client.get("/api/chat/sessions/chat-del")
    assert gone.status_code == 404 and gone.json()["detail"]["code"] == "not_found"

    turn_activity.begin("chat-running")
    try:
        running = client.get("/api/chat/sessions/chat-running").json()
    finally:
        turn_activity.end("chat-running")
    assert running["active"] is True and running["turn_count"] == 0


def test_session_routes_emit_zoned_utc_timestamps(monkeypatch, tmp_path):
    """#4145: the task store keeps ``last_updated`` as a NAIVE UTC datetime; every chat
    session/turn route must send it with its zone, or a browser reads it as local time (an
    operator at UTC-7 saw 11:11 PM as 6:11 AM). The index, the parked index, the summary and
    the turns all agree on the same zoned instant."""
    from datetime import datetime, timezone

    import operator_api.chat_routes as cr
    import runtime.state as rs

    naive_utc = datetime(2026, 10, 10, 6, 11, 4)  # the SDK's spelling: UTC, no tzinfo
    engine = _seeded_task_engine(
        tmp_path,
        "zoned",
        [{"id": "t1", "context_id": "chat-tz", "state": "TASK_STATE_INPUT_REQUIRED", "at": naive_utc}],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    stamps = [
        client.get("/api/chat/sessions").json()["sessions"][0]["last_updated"],
        client.get("/api/chat/sessions?parked=true").json()["sessions"][0]["last_updated"],
        client.get("/api/chat/sessions/chat-tz").json()["last_updated"],
        client.get("/api/chat/sessions/chat-tz/turns").json()["turns"][0]["last_updated"],
    ]
    assert stamps == ["2026-10-10T06:11:04+00:00"] * 4
    for stamp in stamps:
        assert datetime.fromisoformat(stamp) == naive_utc.replace(tzinfo=timezone.utc)

    # The helper: naive is UTC, an aware value is converted, a stored string is normalized.
    assert cr._utc_iso(None) is None
    assert cr._utc_iso(naive_utc) == "2026-10-10T06:11:04+00:00"
    assert cr._utc_iso(datetime.fromisoformat("2026-10-09T23:11:04-07:00")) == "2026-10-10T06:11:04+00:00"
    assert cr._utc_iso("2026-10-10 06:11:04") == "2026-10-10T06:11:04+00:00"


def test_session_summary_route_without_a_task_store_reports_known(monkeypatch):
    import runtime.state as rs

    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", None, raising=False)
    assert client.get("/api/chat/sessions/chat-x").json() == {
        "session_id": "chat-x",
        "active": False,
        "turn_count": None,
        "last_updated": None,
        "last_state": None,
        # ADR 0130 S2 server-held state: derivable from the turn lock alone here.
        "status": "idle",
        "live_task_id": None,
        "last_change_seq": None,
        "updated_at": None,
    }


def test_delete_session_purges_prompt_snapshots(monkeypatch):
    # Prompt snapshots are conversation-scoped (#2243): deleting a chat purges
    # its captured prompts (other sessions' rows untouched).
    import operator_api.chat_routes as cr

    from observability.prompt_snapshots import prompt_snapshots

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        return None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    prompt_snapshots().record(task_id="t1", session_id="s1", stable_text="P")
    prompt_snapshots().record(task_id="t2", session_id="s2", stable_text="P")

    c = _client(monkeypatch)
    assert c.delete("/api/chat/sessions/s1").json()["deleted"] is True
    assert prompt_snapshots().last_for_session("s1") is None
    assert prompt_snapshots().last_for_session("s2") is not None


def test_delete_session_purges_session_summary(monkeypatch, tmp_path):
    # #2482: the delete dialog says the chat "and its history will be removed" —
    # but the session-summary memory survived and kept riding <prior_sessions>
    # into future prompts. Deleting a chat must remove its summary file(s);
    # other sessions' summaries stay.
    import operator_api.chat_routes as cr

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        return None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    (tmp_path / "s1.json").write_text('{"session_id": "s1"}', encoding="utf-8")
    (tmp_path / "s2.json").write_text('{"session_id": "s2"}', encoding="utf-8")

    c = _client(monkeypatch)
    assert c.delete("/api/chat/sessions/s1").json()["deleted"] is True
    assert not (tmp_path / "s1.json").exists()
    assert (tmp_path / "s2.json").exists()


def test_delete_session_purges_legacy_summary_name(monkeypatch, tmp_path):
    # A pre-encoding build wrote raw-":" filenames on POSIX — the purge must
    # remove every name the summary may live under, not just the encoded one.
    import operator_api.chat_routes as cr

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        return None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    from graph.middleware.memory import session_filename

    sid = "a2a:s1"
    (tmp_path / session_filename(sid)).write_text("{}", encoding="utf-8")

    c = _client(monkeypatch)
    assert c.delete(f"/api/chat/sessions/{sid}").json()["deleted"] is True
    assert not (tmp_path / session_filename(sid)).exists()


# ── GET /api/conversations — Other conversations list, slice S2 ─────────────────


def _origin(*, caller=None, kind=None, on_behalf_of=None, title=None):
    """The ``conversation_origin`` dict slice S1 stores on a thread's opening turn, wrapped as the
    task ``metadata`` column holds it. Only the non-None fields are kept."""
    fields = {"caller": caller, "caller_kind": kind, "on_behalf_of": on_behalf_of, "title": title}
    return {"conversation_origin": {k: v for k, v in fields.items() if v is not None}}


def _user_msg(text, *, incognito=False, hidden=False):
    """One stored history message in the SDK's ``MessageToDict`` shape (role ``ROLE_USER``)."""
    meta = {}
    if incognito:
        meta["incognito"] = True
    if hidden:
        meta["hidden"] = True
    msg = {"role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    return msg


def _seeded_conversations_engine(tmp_path, name, rows):
    """A real SQLite A2A task store for the conversations list. Each row carries
    ``{id, context_id, state, at}`` plus optional ``metadata`` (the opening turn's origin) and
    ``history``."""
    import asyncio

    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/{name}.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for row in rows:
                await conn.execute(
                    TaskModel.__table__.insert(),
                    {
                        "id": row["id"],
                        "context_id": row["context_id"],
                        "kind": "task",
                        "status": {"state": row["state"]},
                        "artifacts": [],
                        "history": row.get("history") or [],
                        "last_updated": row["at"],
                        # The attribute is ``task_metadata``; the DB column is ``metadata``.
                        "metadata": row.get("metadata"),
                    },
                )

    asyncio.run(_seed())
    return engine


def _recent(minutes_ago):
    """A naive-UTC stamp ``minutes_ago`` back — the SDK's spelling, and inside the 7-day window."""
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes_ago)


def test_conversations_lists_non_chat_and_excludes_reserved_and_private(monkeypatch, tmp_path):
    """r1: one row per non-``chat-`` context; the console chats, background jobs, the Activity
    thread, the command palette / Fleet Room (``palette-``) and incognito/hidden threads are never
    listed."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "excl",
        [
            {"id": "a", "context_id": "conv-keep", "state": "TASK_STATE_COMPLETED", "at": _recent(1),
             "metadata": _origin(caller="Claude Code", kind="agent")},
            {"id": "b", "context_id": "chat-123", "state": "TASK_STATE_COMPLETED", "at": _recent(2)},
            {"id": "c", "context_id": "job:abc", "state": "TASK_STATE_COMPLETED", "at": _recent(3)},
            {"id": "d", "context_id": "background:xyz", "state": "TASK_STATE_COMPLETED", "at": _recent(4)},
            {"id": "e", "context_id": "system:activity", "state": "TASK_STATE_COMPLETED", "at": _recent(5)},
            {"id": "f", "context_id": "palette-9", "state": "TASK_STATE_COMPLETED", "at": _recent(6)},
            {"id": "g", "context_id": "conv-incognito", "state": "TASK_STATE_COMPLETED", "at": _recent(7),
             "history": [_user_msg("secret", incognito=True)]},
            {"id": "h", "context_id": "conv-hidden", "state": "TASK_STATE_COMPLETED", "at": _recent(8),
             "history": [_user_msg("secret", hidden=True)]},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    body = client.get("/api/conversations").json()
    assert [r["session_id"] for r in body["conversations"]] == ["conv-keep"]


def test_conversations_rows_list_open_tasks_once_per_request(monkeypatch, tmp_path):
    from unittest.mock import Mock

    import runtime.state as rs
    from tasks.store import TaskStore

    engine = _seeded_conversations_engine(tmp_path, "bound-tasks", [
        {"id": str(i), "context_id": sid, "state": "TASK_STATE_COMPLETED", "at": _recent(i)}
        for i, sid in enumerate(("conv-work", "conv-empty", "conv-other"), start=1)
    ])
    store = TaskStore(str(tmp_path / "issues.db"))
    first = store.create("First", session_id="conv-work")
    second = store.create("Second", session_id="conv-work")
    second = store.update(second["id"], status="in_progress")
    closed = store.create("Finished", session_id="conv-work")
    store.close(closed["id"])
    other = store.create("Other thread", session_id="conv-other")
    store.create("Unbound")
    read = Mock(wraps=store.list)
    monkeypatch.setattr(store, "list", read)
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine)
    monkeypatch.setattr(rs.STATE, "tasks_store", store)

    def rows():
        response = client.get("/api/conversations")
        assert response.status_code == 200
        return {row["session_id"]: row for row in response.json()["conversations"]}

    result = rows()
    assert result["conv-work"]["tasks"] == [
        {key: task[key] for key in ("id", "title", "status")} for task in (first, second)
    ]
    assert result["conv-other"]["tasks"] == [
        {key: other[key] for key in ("id", "title", "status")}
    ]
    assert "tasks" not in result["conv-empty"]
    read.assert_called_once_with(include_closed=False)

    store.close(first["id"])
    store.close(second["id"])
    read.reset_mock()
    assert "tasks" not in rows()["conv-work"]
    read.assert_called_once_with(include_closed=False)


@pytest.mark.parametrize("unavailable", ["missing", "failed"])
def test_conversations_preserved_when_tasks_unavailable(monkeypatch, tmp_path, unavailable):
    from unittest.mock import Mock

    import runtime.state as rs

    engine = _seeded_conversations_engine(tmp_path, "unavailable-tasks", [
        {"id": "1", "context_id": "conv-keep", "state": "TASK_STATE_COMPLETED", "at": _recent(1)}
    ])
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine)
    store = None if unavailable == "missing" else SimpleNamespace(list=Mock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(rs.STATE, "tasks_store", store)
    response = client.get("/api/conversations")
    assert response.status_code == 200
    (row,) = response.json()["conversations"]
    assert row["session_id"] == "conv-keep"
    assert "tasks" not in row


def test_conversations_row_fields_group_and_origin_labels(monkeypatch, tmp_path):
    """r2 + r4: every row carries the documented fields; ``for_you`` follows
    caller_kind/on_behalf_of; a no-metadata thread is automated "From another agent"; the origin
    labels cover caller+on_behalf_of, bare caller, delegation and API."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "fields",
        [
            {"id": "1", "context_id": "conv-josh", "state": "TASK_STATE_INPUT_REQUIRED", "at": _recent(1),
             "metadata": _origin(caller="Claude Code", kind="person", on_behalf_of="Josh", title="Friction triage")},
            {"id": "2", "context_id": "conv-cc", "state": "TASK_STATE_COMPLETED", "at": _recent(2),
             "metadata": _origin(caller="Claude Code", kind="person", title="A chat")},
            {"id": "3", "context_id": "conv-del", "state": "TASK_STATE_COMPLETED", "at": _recent(3),
             "metadata": _origin(caller="protoEngineer", kind="agent", title="Release 1.2")},
            {"id": "4", "context_id": "api-42-abc", "state": "TASK_STATE_COMPLETED", "at": _recent(4)},
            {"id": "5", "context_id": "conv-bare", "state": "TASK_STATE_COMPLETED", "at": _recent(5),
             "history": [_user_msg("hello there")]},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    rows = {r["session_id"]: r for r in client.get("/api/conversations").json()["conversations"]}

    josh = rows["conv-josh"]
    # conv-josh stored a person caller on a person's behalf, so its row carries all three
    # display-only origin fields (spec §8) alongside the base fields.
    assert set(josh) == {
        "session_id", "title", "origin_label", "group", "last_updated", "turn_count", "active", "last_state",
        "caller", "caller_kind", "on_behalf_of",
    }
    assert josh["origin_label"] == "From Claude Code for Josh"
    assert josh["group"] == "for_you"
    assert josh["title"] == "Friction triage"
    assert (josh["caller"], josh["caller_kind"], josh["on_behalf_of"]) == ("Claude Code", "person", "Josh")
    assert josh["turn_count"] == 1
    assert josh["active"] is False
    assert josh["last_state"] == "TASK_STATE_INPUT_REQUIRED"
    assert josh["last_updated"].endswith("+00:00")

    assert rows["conv-cc"]["origin_label"] == "From Claude Code" and rows["conv-cc"]["group"] == "for_you"
    assert rows["conv-del"]["origin_label"] == "Delegation from protoEngineer"
    assert rows["conv-del"]["group"] == "automated"
    assert rows["api-42-abc"]["origin_label"] == "From the API"
    bare = rows["conv-bare"]
    assert bare["origin_label"] == "From another agent" and bare["group"] == "automated"


def test_conversations_row_carries_caller_caller_kind_on_behalf_of(monkeypatch, tmp_path):
    """C9a / spec §8: a thread whose opening turn stored ``caller``/``caller_kind``/``on_behalf_of``
    lists with those three display-only fields on its row (fails on main, which emits none of them)."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "origin-fields",
        [
            {"id": "1", "context_id": "conv-cc", "state": "TASK_STATE_COMPLETED", "at": _recent(1),
             "metadata": _origin(caller="Claude Code", kind="agent", on_behalf_of="Josh")},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    (row,) = client.get("/api/conversations").json()["conversations"]
    assert row["caller"] == "Claude Code"
    assert row["caller_kind"] == "agent"
    assert row["on_behalf_of"] == "Josh"


def test_conversations_row_omits_origin_fields_when_none_stored(monkeypatch, tmp_path):
    """r2: a thread with NO stored origin lists WITHOUT the three fields (absent keys, never null
    strings), and its ``origin_label`` is unchanged."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "no-origin",
        [
            {"id": "1", "context_id": "conv-bare", "state": "TASK_STATE_COMPLETED", "at": _recent(1),
             "history": [_user_msg("hello there")]},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    (row,) = client.get("/api/conversations").json()["conversations"]
    assert "caller" not in row and "caller_kind" not in row and "on_behalf_of" not in row
    assert row["origin_label"] == "From another agent"


def test_conversations_row_drops_unrecognised_caller_kind(monkeypatch, tmp_path):
    """r3: an unrecognised stored ``caller_kind`` is NOT emitted — the server never guesses a
    person — while a recognised sibling field on the same row still rides through."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "bad-kind",
        [
            {"id": "1", "context_id": "conv-weird", "state": "TASK_STATE_COMPLETED", "at": _recent(1),
             "metadata": _origin(caller="mystery", kind="robot")},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    (row,) = client.get("/api/conversations").json()["conversations"]
    assert row["caller"] == "mystery"
    assert "caller_kind" not in row


def test_conversations_title_fallbacks(monkeypatch, tmp_path):
    """r3: stored title wins; else the first line of the first user message (Markdown stripped,
    80 chars); else "Conversation from <origin>"."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "titles",
        [
            {"id": "1", "context_id": "conv-stored", "state": "TASK_STATE_COMPLETED", "at": _recent(1),
             "metadata": _origin(caller="protoEngineer", kind="agent", title="Stored title"),
             "history": [_user_msg("# ignored heading")]},
            {"id": "2", "context_id": "conv-firstline", "state": "TASK_STATE_COMPLETED", "at": _recent(2),
             "metadata": _origin(caller="brandLaunch", kind="agent"),
             "history": [_user_msg("## **Ship** the [release](http://x) now\nsecond line")]},
            {"id": "3", "context_id": "conv-longline", "state": "TASK_STATE_COMPLETED", "at": _recent(3),
             "history": [_user_msg("x " * 60)]},
            {"id": "4", "context_id": "api-7-z", "state": "TASK_STATE_COMPLETED", "at": _recent(4)},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    rows = {r["session_id"]: r for r in client.get("/api/conversations").json()["conversations"]}
    assert rows["conv-stored"]["title"] == "Stored title"
    # Leading list/heading markers, emphasis and link syntax shed; only the first line kept.
    assert rows["conv-firstline"]["title"] == "Ship the release now"
    assert len(rows["conv-longline"]["title"]) == 80 and rows["conv-longline"]["title"].endswith("…")
    assert rows["api-7-z"]["title"] == "Conversation from the API"


def test_conversations_ordering_needs_you_running_newest_by_group(monkeypatch, tmp_path):
    """r4: within a group — needs you, then running, then newest; ``for_you`` before
    ``automated``."""
    import runtime.state as rs

    fy = lambda **kw: _origin(caller="Claude Code", kind="person", **kw)  # noqa: E731 — compact for_you origin
    engine = _seeded_conversations_engine(
        tmp_path,
        "order",
        [
            # for_you group: idle-new, idle-old, running, needs-you (seeded out of order on purpose).
            {"id": "1", "context_id": "fy-idle-new", "state": "TASK_STATE_COMPLETED", "at": _recent(1), "metadata": fy()},
            {"id": "2", "context_id": "fy-idle-old", "state": "TASK_STATE_COMPLETED", "at": _recent(9), "metadata": fy()},
            {"id": "3", "context_id": "fy-running", "state": "TASK_STATE_WORKING", "at": _recent(5), "metadata": fy()},
            {"id": "4", "context_id": "fy-needs", "state": "TASK_STATE_INPUT_REQUIRED", "at": _recent(7), "metadata": fy()},
            # automated group: one needs-you — still sorts AFTER every for_you row.
            {"id": "5", "context_id": "auto-needs", "state": "TASK_STATE_INPUT_REQUIRED", "at": _recent(2),
             "metadata": _origin(caller="protoEngineer", kind="agent")},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    order = [r["session_id"] for r in client.get("/api/conversations").json()["conversations"]]
    assert order == ["fy-needs", "fy-running", "fy-idle-new", "fy-idle-old", "auto-needs"]


def test_conversations_window_before_paging_and_limit(monkeypatch, tmp_path):
    """r4: the default 7-day window hides older threads; ``before=`` pages into them; ``limit``
    caps (at 50)."""
    from datetime import timedelta

    import runtime.state as rs

    recent_at = _recent(60)  # ~1h ago, inside the window
    old_at = _recent(60 * 24 * 10)  # ~10 days ago, outside it
    origin = _origin(caller="Claude Code", kind="agent")
    engine = _seeded_conversations_engine(
        tmp_path,
        "window",
        [
            {"id": "1", "context_id": "conv-recent", "state": "TASK_STATE_COMPLETED", "at": recent_at, "metadata": origin},
            {"id": "2", "context_id": "conv-old", "state": "TASK_STATE_COMPLETED", "at": old_at, "metadata": origin},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    # Default window: only the recent thread.
    assert [r["session_id"] for r in client.get("/api/conversations").json()["conversations"]] == ["conv-recent"]

    # Page older than a 5-day-ago cursor: only the 10-day-old thread.
    cursor = (_recent(0) - timedelta(days=5)).isoformat()
    paged = client.get(f"/api/conversations?before={cursor}").json()["conversations"]
    assert [r["session_id"] for r in paged] == ["conv-old"]

    # limit is capped at 50 and honoured.
    assert len(client.get("/api/conversations?limit=1").json()["conversations"]) == 1
    assert client.get("/api/conversations?limit=999").status_code == 200


def test_conversations_group_filter(monkeypatch, tmp_path):
    """r2: ``group=`` returns only that group's rows."""
    import runtime.state as rs

    engine = _seeded_conversations_engine(
        tmp_path,
        "groupf",
        [
            {"id": "1", "context_id": "conv-fy", "state": "TASK_STATE_COMPLETED", "at": _recent(1),
             "metadata": _origin(caller="Claude Code", kind="person")},
            {"id": "2", "context_id": "conv-auto", "state": "TASK_STATE_COMPLETED", "at": _recent(2),
             "metadata": _origin(caller="protoEngineer", kind="agent")},
        ],
    )
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)

    assert [r["session_id"] for r in client.get("/api/conversations?group=for_you").json()["conversations"]] == [
        "conv-fy"
    ]
    assert [r["session_id"] for r in client.get("/api/conversations?group=automated").json()["conversations"]] == [
        "conv-auto"
    ]


def test_conversations_without_a_task_store_degrades(monkeypatch):
    """A headless app (no task engine) answers an empty list with a reason, not a 500."""
    import runtime.state as rs

    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", None, raising=False)
    body = client.get("/api/conversations").json()
    assert body["conversations"] == [] and "reason" in body


def test_compact_session_route(monkeypatch):
    # The route is a thin pass-through to server.chat.compact_session — forwards the
    # path session_id and returns the compaction result dict verbatim.
    import operator_api.chat_routes as cr

    seen: list[str] = []

    async def _fake_compact(session_id):
        seen.append(session_id)
        return {
            "summary": "s",
            "archived_chunks": 2,
            "kept": 4,
            "removed": 9,
            "archived": True,
            "refused": False,
            "reason": "",
            "message": "Compacted this conversation",
        }

    monkeypatch.setattr(cr, "compact_session", _fake_compact)
    c = _client(monkeypatch)
    body = c.post("/api/chat/sessions/s1/compact").json()
    assert seen == ["s1"]
    assert body["removed"] == 9 and body["kept"] == 4 and body["archived"] is True
    assert body["message"] == "Compacted this conversation"


def test_compact_session_route_available_on_prod_channel(monkeypatch):
    # #2785 / ADR 0101 D5: the chat.compact dev flag expired past its own
    # remove_by; the never-lossy manual compaction is generally available — the
    # prod channel reaches compact_session with no gate in the way.
    import operator_api.chat_routes as cr

    monkeypatch.delenv("PROTOAGENT_FLAG_CHAT_COMPACT", raising=False)
    monkeypatch.setenv("PROTOAGENT_CHANNEL", "prod")
    called: list[str] = []

    async def _fake_compact(session_id):
        called.append(session_id)
        return {"refused": False, "message": "ok"}

    monkeypatch.setattr(cr, "compact_session", _fake_compact)
    c = _client(monkeypatch)
    resp = c.post("/api/chat/sessions/s1/compact")
    assert resp.status_code == 200
    assert called == ["s1"]


def test_rewind_session_route(monkeypatch):
    # The route is a thin pass-through to server.chat.rewind_session — forwards the
    # path session_id + body target (message_id / content / index) and returns the
    # rewind result dict verbatim.
    import operator_api.chat_routes as cr

    seen: list[dict] = []

    async def _fake_rewind(session_id, *, message_id=None, index=None, content=None, occurrence=None, before=False):
        seen.append(
            {
                "session_id": session_id,
                "message_id": message_id,
                "index": index,
                "content": content,
                "occurrence": occurrence,
                "before": before,
            }
        )
        return {"found": True, "kept": 4, "removed": 2, "reason": "", "message": "Rewound"}

    monkeypatch.setattr(cr, "rewind_session", _fake_rewind)
    c = _client(monkeypatch)
    body = c.post("/api/chat/sessions/s1/rewind", json={"message_id": "m9", "content": "the answer"}).json()
    assert seen == [
        {
            "session_id": "s1",
            "message_id": "m9",
            "index": None,
            "content": "the answer",
            "occurrence": None,
            "before": False,
        }
    ]
    # The Regenerate path (#2491) requests the exclusive cut.
    c.post("/api/chat/sessions/s1/rewind", json={"content": "q", "before": True})
    assert seen[-1]["before"] is True
    assert body["removed"] == 2 and body["kept"] == 4 and body["found"] is True
    assert body["message"] == "Rewound"


def test_delete_session_cleans_ephemeral_attachments(monkeypatch):
    """Deleting a chat drops its session-scoped attachment chunks."""
    import operator_api.chat_routes as cr
    import runtime.state as rs

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        return None

    ns: list[str] = []

    class _Store:
        def delete_by_namespace(self, namespace):
            ns.append(namespace)
            return 3

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    c = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "knowledge_store", _Store(), raising=False)
    assert c.delete("/api/chat/sessions/s1").json()["deleted"] is True
    assert ns == ["attach:s1"]


def test_delete_session_forgets_delegate_conversations(monkeypatch):
    """Deleting a chat drops the A2A ``contextId`` a room's `a2a` participants hold for
    it (#3360). Same promise the attachment / prompt-snapshot / session-summary purges
    beside it make: without this, the next address rejoins the deleted conversation on
    the peer and the removed history comes back in the participant's voice."""
    import operator_api.chat_routes as cr

    async def _fake_retire(thread_id, *, harvest=None, cascade=True):
        return None

    forgotten: list[str] = []

    class _Roster:
        def forget_conversation(self, key):
            forgotten.append(key)
            return 1

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    c = _client(monkeypatch)
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "delegate_registry", _Roster(), raising=False)
    monkeypatch.setattr(rs.STATE, "thread_id_resolver", None, raising=False)
    assert c.delete("/api/chat/sessions/s1").json()["deleted"] is True
    # Both retired prefixes, plus the resolver's own answer for a fork that scopes
    # threads off request metadata (#571) — which here IS the default, so it collapses.
    assert forgotten == ["a2a:s1", "chat:s1"]


def test_healthz_ready_and_echoes_ui(monkeypatch):
    c = _client(monkeypatch, graph=object())
    r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json()["graph_compiled"] is True and r.json()["ui"] == "none"


def test_healthz_503_when_graph_none(monkeypatch):
    c = _client(monkeypatch, graph=None)
    r = c.get("/healthz")
    assert r.status_code == 503 and r.json()["ok"] is False


@pytest.mark.parametrize("ready", [True, False])
def test_healthz_public_version_and_monotonic_uptime(monkeypatch, ready):
    import operator_api.chat_routes as cr
    from a2a_impl import auth
    from infra.paths import package_version

    c = _client(monkeypatch, graph=object() if ready else None)
    c.app.add_middleware(auth.A2AAuthMiddleware)
    monkeypatch.setattr(auth, "_BEARER", ["console-token"])
    monkeypatch.setattr(cr, "_PROCESS_STARTED_AT", 100.0)
    # Replace only the route module's clock, leaving the test client's clock intact.
    clock = SimpleNamespace(monotonic=lambda: 100.9)
    monkeypatch.setattr(cr, "time", clock)
    monkeypatch.setattr("graph.config_io.is_setup_complete", lambda: True)

    r = c.get("/healthz")
    assert r.status_code == (200 if ready else 503)
    body = r.json()
    assert body == {
        "ok": ready,
        "graph_compiled": ready,
        "setup_complete": True,
        "ui": "none",
        "model": None,
        "version": package_version(),
        "uptime_s": 0,
    }
    assert isinstance(body["version"], str)
    assert type(body["uptime_s"]) is int
    clock.monotonic = lambda: 103.4
    assert c.get("/healthz").json()["uptime_s"] == 3


def test_steer_enqueue_then_cancel_roundtrip(monkeypatch):
    # Full HTTP lifecycle of the steer endpoints: POST queues, GET peeks, DELETE
    # cancels a still-queued message, and a second DELETE reports too-late.
    from graph import steering

    steering._reset()
    c = _client(monkeypatch)
    posted = c.post("/api/chat/sessions/s1/steer", json={"id": "m1", "text": "do X instead"}).json()
    assert posted == {"ok": True, "id": "m1", "pending": 1}
    assert c.get("/api/chat/sessions/s1/steer").json() == {
        "pending": [{"id": "m1", "text": "do X instead"}],
        "drained": [],
        "started": {},
    }

    # ✕ before the turn folds it in → removed, queue empties.
    assert c.delete("/api/chat/sessions/s1/steer/m1").json() == {"removed": True, "pending": 0}
    # ✕ again (or after it's drained) → too late, nothing removed.
    assert c.delete("/api/chat/sessions/s1/steer/m1").json() == {"removed": False, "pending": 0}
    steering._reset()


def test_steer_read_reports_what_a_turn_folded_in(monkeypatch):
    """The console can't tell a message the agent READ from one that never arrived by
    absence from the queue alone — the queue is in-memory and the live boundary marker is
    best-effort. `drained` is the server answering it, which is what keeps a read message
    from sitting "queued" under the answer that used it (#3446 review N2)."""
    from graph import steering
    from graph.middleware.steering import SteeringMiddleware

    steering._reset()
    c = _client(monkeypatch)
    try:
        c.post("/api/chat/sessions/s1/steer", json={"id": "m1", "text": "yes 2024 as proposed"})
        assert c.get("/api/chat/sessions/s1/steer").json()["drained"] == []

        # The turn folds it in (the sync middleware path — the one that emitted nothing).
        SteeringMiddleware().before_model({"session_id": "s1", "messages": []}, None)

        read = c.get("/api/chat/sessions/s1/steer").json()
        assert read["pending"] == [] and read["drained"] == ["m1"]
    finally:
        steering._reset()


def test_server_turn_interject_is_task_scoped_and_noops_when_stale(monkeypatch):
    import importlib

    from graph import steering

    turn_control = importlib.import_module("server.turn_control")
    steering._reset()
    turn_control._LIVE_SERVER_TURNS.clear()
    turn_control._ATTENDED_SESSIONS.clear()
    c = _client(monkeypatch)
    turn_control.mark_session_attended("s1")
    try:
        turn_control.register_live_server_turn("s1", "task-1", origin="scheduler", trigger="job-1")
        posted = c.post(
            "/api/chat/sessions/s1/server-turns/task-1/interject",
            json={"id": "m1", "text": "change course"},
        ).json()
        assert posted == {"ok": True, "id": "m1", "pending": 1}
        assert steering.pending_items("s1") == [{"id": "m1", "text": "change course"}]

        dup = c.post(
            "/api/chat/sessions/s1/server-turns/task-1/interject",
            json={"id": "m1", "text": "change course"},
        ).json()
        assert dup == {"ok": False, "reason": "duplicate", "id": "m1", "pending": 1}

        wrong = c.post(
            "/api/chat/sessions/s2/server-turns/task-1/interject",
            json={"id": "m2", "text": "wrong session"},
        ).json()
        assert wrong == {"ok": False, "reason": "not_live", "pending": 0}
        assert steering.pending("s2") == 0

        turn_control.finish_live_server_turn("s1", "task-1")
        stale = c.post(
            "/api/chat/sessions/s1/server-turns/task-1/interject",
            json={"id": "m3", "text": "too late"},
        ).json()
        assert stale == {"ok": False, "reason": "not_live", "pending": 0}
    finally:
        steering._reset()
        turn_control._LIVE_SERVER_TURNS.clear()
        turn_control._ATTENDED_SESSIONS.clear()


def test_delegation_list_and_cancel_roundtrip(monkeypatch):
    # HTTP lifecycle of the Tier 2 delegation routes: GET lists in-flight `task`
    # delegations; POST cancels one (the route hits graph.delegations directly).
    from graph import delegations

    class _Fake:
        def __init__(self):
            self.cancelled = False

        def done(self):
            return self.cancelled

        def cancel(self):
            self.cancelled = True

    delegations._RUNNING.clear()
    c = _client(monkeypatch)
    assert c.get("/api/chat/sessions/s1/delegations").json() == {"running": []}

    f = _Fake()
    delegations.register("s1", "d1", f, label="research X")
    assert c.get("/api/chat/sessions/s1/delegations").json() == {"running": [{"id": "d1", "label": "research X"}]}
    # Cancel the live delegation → cancelled; still counted (the tool's finally
    # unregisters once the task actually unwinds, not the route).
    assert c.post("/api/chat/sessions/s1/delegations/d1/cancel").json() == {"cancelled": True, "running": 1}
    assert f.cancelled is True
    # Cancel again (already cancelling) and an unknown id → both too-late/false.
    assert c.post("/api/chat/sessions/s1/delegations/d1/cancel").json() == {"cancelled": False, "running": 1}
    assert c.post("/api/chat/sessions/s1/delegations/nope/cancel").json() == {"cancelled": False, "running": 1}
    delegations._RUNNING.clear()


def test_openai_models_and_completion(monkeypatch):
    c = _client(monkeypatch)
    models = c.get("/v1/models").json()
    assert models["data"][0]["id"] == "protoagent"
    comp = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "yo"}]}).json()
    assert comp["choices"][0]["message"]["content"] == "echo:yo"
    assert comp["model"] == "protoagent"


def test_openai_completions_threads_incognito(monkeypatch):
    # /v1 must expose incognito (ADR 0069) like /api/chat + A2A do, so a programmatic
    # caller (eval/benchmark harness) can run a turn with no memory injection.
    import operator_api.chat_routes as cr

    seen: list[bool] = []

    async def _fake_chat(message, session_id, *, model=None, incognito=False, hitl_resume=False, images=None, **_kw):
        seen.append(incognito)
        return [{"role": "assistant", "content": "ok"}]

    c = _client(monkeypatch)
    monkeypatch.setattr(cr, "chat", _fake_chat)

    c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})
    c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}], "incognito": True})
    assert seen == [False, True]  # default off (unchanged); opt-in honored


def test_openai_streaming(monkeypatch):
    c = _client(monkeypatch)
    r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "yo"}], "stream": True})
    assert r.headers["content-type"].startswith("text/event-stream")
    frames = [ln for ln in r.text.splitlines() if ln.startswith("data: ")]
    first = json.loads(frames[0][len("data: ") :])
    assert first["choices"][0]["delta"]["content"] == "echo:yo"
    assert frames[-1] == "data: [DONE]"


def test_export_session_route(monkeypatch):
    # Thin pass-through to server.chat.export_session — forwards the path session_id
    # plus the optional ?title, and returns the export result dict verbatim. No
    # developer-flag gate: export is read-only (unlike /compact), so there's nothing
    # to guard behind a pre-release flag.
    import operator_api.chat_routes as cr

    seen: list[tuple] = []

    async def _fake_export(session_id, *, title=None):
        seen.append((session_id, title))
        return {
            "found": True,
            "markdown": "# Chat export\n\n## User\n\nhi\n",
            "message_count": 2,
            "redactions": ["openai-key"],
            "reason": "ok",
            "message": "Exported 2 message(s) as Markdown.",
        }

    monkeypatch.setattr(cr, "export_session", _fake_export)
    c = _client(monkeypatch)
    body = c.get("/api/chat/sessions/s1/export?title=My%20Chat").json()
    assert seen == [("s1", "My Chat")]
    assert body["found"] is True and body["message_count"] == 2
    assert body["markdown"].startswith("# Chat export")
    # The redaction summary must survive to the caller — it's what the operator
    # reviews before sharing.
    assert body["redactions"] == ["openai-key"]


def test_aside_session_route(monkeypatch):
    # Thin pass-through to server.chat.aside_session — forwards the path session_id +
    # the body's question, returns the result verbatim. POST (it runs a turn), no
    # developer-flag gate.
    import operator_api.chat_routes as cr

    seen: list[tuple] = []

    async def _fake_aside(session_id, question, **_k):
        seen.append((session_id, question))
        return {"found": True, "answer": "42", "reason": "ok", "message": ""}

    monkeypatch.setattr(cr, "aside_session", _fake_aside)
    c = _client(monkeypatch)
    body = c.post("/api/chat/sessions/s1/aside", json={"question": "what's the answer?"}).json()
    assert seen == [("s1", "what's the answer?")]
    assert body["found"] is True and body["answer"] == "42"


def test_aside_session_route_reports_a_model_error_structurally(monkeypatch):
    # #3929: a provider error inside the side turn used to escape as a plain-text 500.
    # It is now the endpoint's own {found, answer, reason, message} shape at 502 — the
    # REAL aside_session + run_aside run here; only the graph's model call fails.
    import runtime.state as rs

    class _Snap:
        values = {"messages": []}

    class _FailingGraph:
        async def aget_state(self, config):
            return _Snap()

        async def ainvoke(self, graph_input, config):
            raise RuntimeError("Error code: 429 - rate limited")

    c = _client(monkeypatch, graph=_FailingGraph())
    monkeypatch.setattr(rs.STATE, "checkpointer", object(), raising=False)
    monkeypatch.setattr(rs.STATE, "checkpoint_path", None, raising=False)
    resp = c.post("/api/chat/sessions/s1/aside", json={"question": "what did we decide?"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["found"] is False and body["answer"] == "" and body["reason"] == "model_error"
    assert "rate limited" in body["message"]
    assert body["detail"] == body["message"]  # the console's generic error parser reads `detail`


def test_fork_session_route(monkeypatch):
    # Thin pass-through to server.chat.fork_session (#2803) — forwards the path
    # session_id, the new_session_id, and the rewind-shaped target spec.
    import operator_api.chat_routes as cr

    seen: list[tuple] = []

    async def _fake_fork(session_id, new_session_id, **kw):
        seen.append((session_id, new_session_id, kw.get("content"), kw.get("occurrence")))
        return {
            "found": True,
            "kept": 4,
            "discarded": 2,
            "reason": "",
            "message": "Forked with 4 message(s) of real context.",
        }

    monkeypatch.setattr(cr, "fork_session", _fake_fork)
    c = _client(monkeypatch)
    body = c.post(
        "/api/chat/sessions/s1/fork",
        json={"new_session_id": "s2", "content": "answer1", "occurrence": 1},
    ).json()
    assert seen == [("s1", "s2", "answer1", 1)]
    assert body["found"] is True and body["kept"] == 4
    assert "real context" in body["message"]


# ── ADR 0104: the session turns read API (Swap & Resume S5) ────────────────────


def test_session_index_is_bounded_recent_and_grouped(monkeypatch, tmp_path):
    """A fresh browser can discover session ids without downloading turns."""
    import asyncio
    from datetime import datetime, timezone

    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/session-index.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                TaskModel.__table__.insert(),
                [
                    {
                        "id": "a-1",
                        "context_id": "chat-a",
                        "kind": "task",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [],
                        "history": [],
                        "last_updated": datetime(2026, 8, 19, 12, 1, tzinfo=timezone.utc),
                    },
                    {
                        "id": "a-2",
                        "context_id": "chat-a",
                        "kind": "task",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [],
                        "history": [],
                        "last_updated": datetime(2026, 8, 19, 12, 3, tzinfo=timezone.utc),
                    },
                    {
                        "id": "b-1",
                        "context_id": "chat-b",
                        "kind": "task",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [],
                        "history": [],
                        "last_updated": datetime(2026, 8, 19, 12, 2, tzinfo=timezone.utc),
                    },
                    {  # non-console A2A contexts must not become chat tabs
                        "id": "activity-1",
                        "context_id": "activity:scheduler",
                        "kind": "task",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [],
                        "history": [],
                        "last_updated": datetime(2026, 8, 19, 12, 4, tzinfo=timezone.utc),
                    },
                ],
            )

    asyncio.run(_seed())
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    body = _client(monkeypatch).get("/api/chat/sessions?limit=1").json()
    assert body == {
        "sessions": [
            {
                "session_id": "chat-a",
                "last_updated": "2026-08-19T12:03:00+00:00",
                "turn_count": 2,
                "last_task_id": "a-2",
                # ADR 0130 S6: the server-held title (None until a client registers/renames it).
                "title": None,
                # ADR 0130 S2 server-held state (newest turn settled, nothing in flight).
                "status": "idle",
                "live_task_id": None,
                "last_change_seq": None,
                "updated_at": "2026-08-19T12:03:00+00:00",
            }
        ],
        # ADR 0130 S6: no session is closed in this scope.
        "closed": [],
    }


def test_session_index_breaks_equal_timestamps_by_context_id(monkeypatch, tmp_path):
    """Newest-first discovery is deterministic when database timestamps tie."""
    import asyncio
    from datetime import datetime, timezone

    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/session-index-ties.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            at = datetime(2026, 8, 19, 12, 3, tzinfo=timezone.utc)
            await conn.execute(
                TaskModel.__table__.insert(),
                [
                    {"id": "t-a", "context_id": "chat-a", "kind": "task", "status": {}, "last_updated": at},
                    {"id": "t-b", "context_id": "chat-b", "kind": "task", "status": {}, "last_updated": at},
                ],
            )

    asyncio.run(_seed())
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    rows = _client(monkeypatch).get("/api/chat/sessions?limit=2").json()["sessions"]
    assert [row["session_id"] for row in rows] == ["chat-b", "chat-a"]


def test_session_index_names_the_newest_created_turn_and_skips_tombstones(monkeypatch, tmp_path):
    """``last_task_id`` is the session's newest-CREATED turn, not its last-changed one.

    A client holding turns the store already swept compares it against its own turns to
    tell it is behind; a count cannot (ADR 0104). A pause a plain message moved to a new
    task leaves the old task to settle AFTER the new one parks, so last-change order
    would name the wrong turn. A retired session stays out of the index."""
    import asyncio
    from datetime import datetime, timezone

    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy.ext.asyncio import create_async_engine

    from operator_api.chat_routes import _ensure_chat_tombstones, _record_chat_tombstone

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/session-index-newest.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _ensure_chat_tombstones(conn)
            row = {"kind": "task", "status": {"state": "TASK_STATE_COMPLETED"}, "artifacts": [], "history": []}
            await conn.execute(
                TaskModel.__table__.insert(),
                [  # inserted (= created) in this order; the older task settles last
                    {**row, "id": "old", "context_id": "chat-a", "last_updated": datetime(2026, 8, 19, 12, 5, tzinfo=timezone.utc)},
                    {**row, "id": "new", "context_id": "chat-a", "last_updated": datetime(2026, 8, 19, 12, 4, tzinfo=timezone.utc)},
                    {**row, "id": "gone", "context_id": "chat-gone", "last_updated": datetime(2026, 8, 19, 12, 6, tzinfo=timezone.utc)},
                ],
            )
            await _record_chat_tombstone(conn, "chat-gone")

    asyncio.run(_seed())
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    rows = _client(monkeypatch).get("/api/chat/sessions").json()["sessions"]
    assert rows == [
        {
            "session_id": "chat-a",
            "last_updated": "2026-08-19T12:05:00+00:00",
            "turn_count": 2,
            "last_task_id": "new",
            "title": None,  # ADR 0130 S6: no client has registered a title here
            "status": "idle",
            "live_task_id": None,
            "last_change_seq": None,
            "updated_at": "2026-08-19T12:05:00+00:00",
        }
    ]


def test_session_index_parked_lists_sessions_whose_newest_turn_waits(monkeypatch, tmp_path):
    """``?parked=true`` (#3957): only console sessions whose NEWEST turn is parked on the
    operator, newest first, each with ``last_state`` — however old, so a fresh browser can
    pin them past the newest-N index. A context whose parked row is not its newest turn
    (a pause moved on, or an orphan a later turn ran past), a non-console context and a
    deleted session are left out; ``limit`` bounds the list."""
    from datetime import datetime, timedelta, timezone

    import operator_api.chat_routes as cr
    import runtime.state as rs

    t0 = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    at = lambda minutes: t0 + timedelta(minutes=minutes)  # noqa: E731
    rows = [
        # Parked long ago, then 60 newer sessions bury it under the newest-N index.
        {"id": "old-1", "context_id": "chat-old-parked", "state": "TASK_STATE_COMPLETED", "at": at(0)},
        {"id": "old-2", "context_id": "chat-old-parked", "state": "TASK_STATE_INPUT_REQUIRED", "at": at(1)},
        {"id": "auth-1", "context_id": "chat-auth", "state": "TASK_STATE_AUTH_REQUIRED", "at": at(2)},
        # A parked row a newer turn ran past: the session is not parked.
        {"id": "past-1", "context_id": "chat-ran-past", "state": "TASK_STATE_INPUT_REQUIRED", "at": at(3)},
        {"id": "past-2", "context_id": "chat-ran-past", "state": "TASK_STATE_COMPLETED", "at": at(4)},
        {"id": "act-1", "context_id": "activity:scheduler", "state": "TASK_STATE_INPUT_REQUIRED", "at": at(5)},
        {"id": "del-1", "context_id": "chat-deleted", "state": "TASK_STATE_INPUT_REQUIRED", "at": at(6)},
    ] + [
        {"id": f"bulk-{i}", "context_id": f"chat-bulk-{i:02d}", "state": "TASK_STATE_COMPLETED", "at": at(10 + i)}
        for i in range(60)
    ]
    engine = _seeded_task_engine(tmp_path, "parked-index", rows)

    async def _fake_retire(_thread_id, *, harvest=False, cascade=True):
        return None

    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    client = _client(monkeypatch)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    assert client.delete("/api/chat/sessions/chat-deleted").json()["deleted"] is True

    newest = client.get("/api/chat/sessions?limit=50").json()["sessions"]
    assert "chat-old-parked" not in {row["session_id"] for row in newest}  # the bug's premise

    body = client.get("/api/chat/sessions?limit=50&parked=true").json()
    assert body["sessions"] == [
        {
            "session_id": "chat-auth",
            "last_updated": "2026-09-01T12:02:00+00:00",
            "turn_count": 1,
            "last_state": "TASK_STATE_AUTH_REQUIRED",
        },
        {
            "session_id": "chat-old-parked",
            "last_updated": "2026-09-01T12:01:00+00:00",
            "turn_count": 2,
            "last_state": "TASK_STATE_INPUT_REQUIRED",
        },
    ]
    capped = client.get("/api/chat/sessions?limit=1&parked=true").json()["sessions"]
    assert [row["session_id"] for row in capped] == ["chat-auth"]


def test_session_index_parked_degrades_without_a_store(monkeypatch):
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", None, raising=False)
    body = _client(monkeypatch).get("/api/chat/sessions?parked=true").json()
    assert body["sessions"] == [] and "not initialized" in body["reason"]


def test_session_index_degrades_without_a_store(monkeypatch):
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", None, raising=False)
    body = _client(monkeypatch).get("/api/chat/sessions").json()
    assert body["sessions"] == [] and "not initialized" in body["reason"]


def test_session_turns_reads_the_task_store(monkeypatch, tmp_path):
    """Turns come back by context_id, ordered, with the raw wire pieces the
    console dispatcher replays (status/artifacts/history) + joined text."""
    import asyncio

    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/tasks.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            from datetime import datetime, timezone

            def row(task_id, minute, state, text, history=None):
                return {
                    "id": task_id,
                    "metadata": {"protoagent_rewound": task_id == "t-2"},
                    "context_id": "sess-1",
                    "kind": "task",
                    "status": {"state": state},
                    "artifacts": [{"parts": [{"text": text}]}],
                    "history": history or [],
                    "last_updated": datetime(2026, 8, 19, 12, minute, tzinfo=timezone.utc),
                }

            await conn.execute(
                TaskModel.__table__.insert(),
                # Inserted in CREATION order, as the SDK store writes them (a task row is
                # inserted once, when the task starts) — the route orders by that (#3963).
                [
                    row(
                        "t-1", 1, "TASK_STATE_COMPLETED", "first answer", history=[{"role": "ROLE_AGENT", "parts": []}]
                    ),
                    row("t-2", 5, "TASK_STATE_COMPLETED", "second answer"),
                    row("t-3", 5, "TASK_STATE_WORKING", "latest partial"),
                    {  # a different session must not leak in
                        "id": "t-x",
                        "metadata": {},
                        "context_id": "sess-OTHER",
                        "kind": "task",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [{"parts": [{"text": "foreign"}]}],
                        "history": [],
                        "last_updated": datetime(2026, 8, 19, 12, 3, tzinfo=timezone.utc),
                    },
                ],
            )

    asyncio.get_event_loop().run_until_complete(_seed()) if False else asyncio.run(_seed())

    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    c = _client(monkeypatch)
    body = c.get("/api/chat/sessions/sess-1/turns?limit=2").json()
    # The bounded tail includes the newest/nonterminal task, then returns it in
    # chronology (creation order), and names the turn still in flight.
    assert [t["task_id"] for t in body["turns"]] == ["t-2", "t-3"]
    assert body["live_task_id"] == "t-3"
    assert body["turns"][0]["text"] == "second answer"
    assert [t["rewound"] for t in body["turns"]] == [True, False]
    assert body["turns"][1]["state"] == "TASK_STATE_WORKING"
    assert all(t["task_id"] != "t-x" for t in body["turns"])


def test_session_turns_degrades_without_a_store(monkeypatch):
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "a2a_task_engine", None, raising=False)
    c = _client(monkeypatch)
    body = c.get("/api/chat/sessions/whatever/turns").json()
    assert body["turns"] == [] and "not initialized" in body["reason"]


def test_delete_session_tombstone_hides_a_late_task_save(monkeypatch, tmp_path):
    """A producer saving after DELETE cannot resurrect the retired chat (#2888)."""
    import asyncio
    from datetime import datetime, timezone

    import operator_api.chat_routes as cr
    import runtime.state as rs
    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/delete-turns.db")

    async def _seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                TaskModel.__table__.insert(),
                {
                    "id": "t-delete",
                    "context_id": "chat-delete",
                    "kind": "task",
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "artifacts": [],
                    "history": [],
                    "last_updated": datetime(2026, 8, 19, 12, 1, tzinfo=timezone.utc),
                },
            )

    async def _fake_retire(_thread_id, *, harvest=False, cascade=True):
        return None

    asyncio.run(_seed())
    monkeypatch.setattr(cr, "_retire_thread", _fake_retire)
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    client = _client(monkeypatch)
    assert client.get("/api/chat/sessions").json()["sessions"][0]["session_id"] == "chat-delete"
    assert client.delete("/api/chat/sessions/chat-delete").json()["deleted"] is True

    async def _late_save():
        async with engine.begin() as conn:
            await conn.execute(
                TaskModel.__table__.insert(),
                {
                    "id": "t-late",
                    "context_id": "chat-delete",
                    "kind": "task",
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "artifacts": [{"parts": [{"text": "late answer"}]}],
                    "history": [],
                    "last_updated": datetime(2026, 8, 19, 12, 2, tzinfo=timezone.utc),
                },
            )

    asyncio.run(_late_save())
    assert client.get("/api/chat/sessions").json()["sessions"] == []
    assert client.get("/api/chat/sessions/chat-delete/turns").json()["turns"] == []

    async def _remaining():
        async with engine.connect() as conn:
            return (await conn.execute(select(TaskModel.id))).fetchall()

    # The late producer really did persist; the durable tombstone, not timing,
    # is what keeps it out of both recovery APIs.
    assert asyncio.run(_remaining()) == [("t-late",)]


def test_chat_tombstones_are_not_count_evicted(monkeypatch, tmp_path):
    """Crossing the former cap cannot reveal an old producer's late save."""
    import asyncio
    from datetime import datetime, timezone

    import operator_api.chat_routes as cr
    import runtime.state as rs
    from a2a.server.tasks.database_task_store import Base, TaskModel
    from sqlalchemy import func, insert, select
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bounded-tombstones.db")

    async def _record_and_count():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            table = await cr._ensure_chat_tombstones(conn)
            deleted_at = datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc)
            await conn.execute(
                insert(table),
                [{"context_id": f"chat-{index:05d}", "deleted_at": deleted_at} for index in range(10_001)],
            )
            # This insert would have triggered the old 10k count eviction.
            await cr._record_chat_tombstone(conn, "chat-new")
            # A producer paused since the oldest retirement saves after the table
            # crossed that boundary. The reader must still honor its tombstone.
            await conn.execute(
                TaskModel.__table__.insert(),
                {
                    "id": "t-very-late",
                    "context_id": "chat-00000",
                    "kind": "task",
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "artifacts": [{"parts": [{"text": "must stay hidden"}]}],
                    "history": [],
                    "last_updated": deleted_at,
                },
            )
            count = await conn.scalar(select(func.count()).select_from(table))
            oldest = await conn.scalar(select(table.c.context_id).where(table.c.context_id == "chat-00000"))
            return count, oldest

    count, oldest = asyncio.run(_record_and_count())
    assert count == 10_002
    assert oldest == "chat-00000"
    monkeypatch.setattr(rs.STATE, "a2a_task_engine", engine, raising=False)
    assert _client(monkeypatch).get("/api/chat/sessions/chat-00000/turns").json()["turns"] == []


def test_api_chat_tags_its_turns_with_an_origin(monkeypatch):
    # #3000: these turns have no A2A task, so the telemetry row is keyed by origin.
    # Without it a /v1 row is indistinguishable from a console one.
    seen = {}
    c = _client(monkeypatch, seen=seen)
    c.post("/api/chat", json={"message": "hi"})
    assert seen["origin"] == "api-chat"


def test_v1_completions_tags_its_turns_with_an_origin(monkeypatch):
    seen = {}
    c = _client(monkeypatch, seen=seen)
    c.post("/v1/chat/completions", json={"model": "protoagent", "messages": [{"role": "user", "content": "hi"}]})
    assert seen["origin"] == "v1"


async def test_concurrent_deletes_of_one_chat_run_one_at_a_time(monkeypatch):
    """A slow delete (harvest runs a model call) invited a retry, and two retirements of one
    thread raced for the checkpoint DB write lock: one failed "database is locked". Deletes of
    the same chat now queue; a different chat is not held up; the lock map empties after."""
    import asyncio

    import httpx

    import operator_api.chat_routes as cr

    active: dict[str, int] = {}
    peak: dict[str, int] = {}
    order: list[str] = []

    async def _slow_retire(thread_id, *, harvest=None, cascade=True):
        sid = thread_id.split(":", 1)[1]
        active[sid] = active.get(sid, 0) + 1
        peak[sid] = max(peak.get(sid, 0), active[sid])
        order.append(thread_id)
        await asyncio.sleep(0.05)
        active[sid] -= 1
        return None

    monkeypatch.setattr(cr, "_retire_thread", _slow_retire)
    app = _client(monkeypatch).app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as ac:
        rs = await asyncio.gather(
            ac.delete("/api/chat/sessions/s1?harvest=true"),
            ac.delete("/api/chat/sessions/s1?harvest=false"),
            ac.delete("/api/chat/sessions/s2"),
        )
    assert [r.status_code for r in rs] == [200, 200, 200]
    assert peak == {"s1": 1, "s2": 1}  # never two retirements of the same chat at once
    first_s1 = order.index("a2a:s1")
    assert order[first_s1 + 1 :].index("chat:s1") < order[first_s1 + 1 :].index("a2a:s1")  # sequential
    assert cr._DELETE_LOCKS == {}


async def test_a_queued_delete_cancelled_while_waiting_leaves_no_lock_behind(monkeypatch):
    import asyncio

    import operator_api.chat_routes as cr

    async with cr._delete_lock("s1"):
        waiter = asyncio.create_task(cr._delete_lock("s1").__aenter__())
        await asyncio.sleep(0)
        assert cr._DELETE_LOCKS["s1"][1] == 2
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        assert cr._DELETE_LOCKS["s1"][1] == 1
    assert cr._DELETE_LOCKS == {}


def test_delete_session_cascade_removes_aside_threads_with_writes_and_media(monkeypatch, tmp_path):
    """Chat delete, end to end through the REAL retirement (ADR 0120 / #4306): the chat's
    thread, its ``::aside-<id>`` and ``:goal-iter-`` sub-threads lose their checkpoints,
    pending writes AND offloaded media — and a different chat whose id merely starts
    with the same characters (``X2`` vs ``X``) keeps all three."""
    import base64
    import hashlib

    import runtime.state as rs
    from langchain_core.messages import HumanMessage, ToolMessage
    from langgraph.graph import END, START, MessagesState, StateGraph

    from graph.checkpointer import build_sqlite_checkpointer

    ck = str(tmp_path / "checkpoints.db")
    saver = build_sqlite_checkpointer(ck)

    def _img(tid: str) -> ToolMessage:
        raw = hashlib.sha256(tid.encode()).digest() * 4096
        url = "data:image/png;base64," + base64.b64encode(raw).decode()
        return ToolMessage(content=[{"type": "image_url", "image_url": {"url": url}}], tool_call_id="c1")

    g = StateGraph(MessagesState)
    g.add_node("tool", lambda s: {"messages": [_img(s["messages"][0].content)]})
    g.add_edge(START, "tool")
    g.add_edge("tool", END)
    app = g.compile(checkpointer=saver)

    gone = ("a2a:X", "a2a:X::aside-0a1b2c", "a2a:X:goal-iter-1")
    kept = ("a2a:X2", "a2a:X2::aside-0a1b2c", "a2a:Xother", "chat:X2")
    threads = gone + kept

    async def _seed():
        for tid in threads:
            await app.ainvoke({"messages": [HumanMessage(content=tid)]}, {"configurable": {"thread_id": tid}})
            # A pending write on the latest checkpoint, as an interrupted turn leaves.
            latest = await saver.aget_tuple({"configurable": {"thread_id": tid}})
            await saver.aput_writes(latest.config, [("messages", [_img(tid + "-w")])], task_id="t-pending")

    import asyncio

    asyncio.run(_seed())

    def _n(table, tid):
        conn = sqlite3.connect(ck)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE thread_id=?", (tid,)).fetchone()[0]
        finally:
            conn.close()

    def _media():
        conn = sqlite3.connect(ck)
        try:
            return conn.execute("SELECT COUNT(*) FROM checkpoint_media").fetchone()[0]
        finally:
            conn.close()

    for tid in threads:
        assert _n("checkpoints", tid) and _n("writes", tid), tid
    assert _media() == 2 * len(threads)  # each thread: its own message image + pending-write image

    monkeypatch.setattr(rs.STATE, "checkpoint_path", ck, raising=False)
    monkeypatch.setattr(rs.STATE, "checkpointer", saver, raising=False)
    monkeypatch.setattr(rs.STATE, "graph_config", None, raising=False)  # no harvest
    c = _client(monkeypatch)
    assert c.delete("/api/chat/sessions/X").json()["deleted"] is True

    for tid in gone:
        assert (_n("checkpoints", tid), _n("writes", tid)) == (0, 0), tid
    for tid in kept:
        assert _n("checkpoints", tid) > 0 and _n("writes", tid) > 0, tid
    assert _media() == 2 * len(kept)  # the deleted chat's images went with it, nobody else's


@pytest.mark.parametrize("backend", ["shared", "plugin", "none"])
@pytest.mark.parametrize("fails", [False, True])
def test_forget_private_history_independent_of_knowledge(monkeypatch, tmp_path, backend, fails):
    """Forget owns private history even when knowledge lives elsewhere or is absent."""
    from runtime.state import STATE
    from knowledge.history import HistoryStore

    async def retire(thread_id, **kwargs):
        if fails:
            raise RuntimeError("retirement failed")
        if thread_id == "a2a:s1":
            history.add("fresh summary", session_id="s1", thread_id=thread_id, kind="summary")
        return "summary"

    c, store, _ = _forget_fixture(monkeypatch, tmp_path, retire=retire)
    history = HistoryStore(tmp_path / "private.db")
    monkeypatch.setattr(STATE, "history_store", history)
    if backend != "shared":
        monkeypatch.setattr(STATE, "knowledge_store", object() if backend == "plugin" else None)
    old = history.add("old archive", session_id="s1", thread_id="a2a:s1", kind="archive")
    goal = history.add("old goal", session_id="other", thread_id="a2a:s1:goal-iter-1", kind="summary")
    report = history.add("report", session_id="s1", kind="report")
    other = history.add("other chat", session_id="s2", kind="archive")
    if fails:
        with pytest.raises(RuntimeError, match="retirement failed"):
            c.delete("/api/chat/sessions/s1?forget=true&harvest=true")
        assert history.get(old) and history.get(goal)
        if backend == "shared":
            assert "old summary" in _contents(store)
    else:
        response = c.delete("/api/chat/sessions/s1?forget=true&harvest=true")
        assert response.status_code == 200
        assert response.json()["forgotten"] >= 2
        assert history.get(old) is None and history.get(goal) is None
        assert "fresh summary" in [row.content for row in history.list_for_session("s1")]
        if backend == "shared":
            assert "old summary" not in _contents(store)
    assert history.get(report) and history.get(other)
    assert history.forget_pending_markers() == {}


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("caller", ["shared", "device", "agent", "fleet", "federation", "legacy"])
def test_sse_verified_principal_from_pairing_and_minter(caller, tmp_path, monkeypatch):
    from starlette.requests import Request
    from starlette.responses import JSONResponse, StreamingResponse
    from a2a_impl import auth
    from operator_api import pairing_routes
    from security import devices

    monkeypatch.setattr(devices, "_registry_path", lambda: tmp_path / "devices.json")
    monkeypatch.setattr(pairing_routes, "_address_set", lambda port: [])
    # Keep auth's process-global settings isolated from other chat-route tests.
    saved = [h[0] for h in (auth._BEARER, auth._FEDERATION, auth._FLEET, auth._API_KEY, auth._ALLOWED_ORIGINS)]
    app = FastAPI()
    pairing_routes.register_pairing_routes(app)

    @app.get("/api/sse-token")
    def mint(request: Request):
        return JSONResponse({"token": auth.sse_token_for(request)})

    @app.get("/api/events")
    def events(request: Request):
        kind = request.state.principal_kind
        data = [kind, auth.is_human_operator(kind), request.state.trust_tier, request.state.credential_scope]
        return StreamingResponse(iter([f"data: {json.dumps(data)}\n\n"]), media_type="text/event-stream")

    auth.install(app, bearer_token="shared", federation_token="fed", fleet_token="fleet",
                 api_key="legacy", allowed_origins_raw="")
    try:
        with TestClient(app) as client:
            token = {"federation": "fed"}.get(caller, caller)
            device = None
            if caller in ("device", "agent"):
                code, _ = devices.start_pairing(kind=caller)
                claim = client.post("/api/pairing/claim", json={"code": code, "name": "phone", "kind": "device"})
                assert claim.status_code == 200
                body = claim.json()
                token, device = body["token"], body["device"]
                assert device["kind"] == caller  # agent code cannot be relabelled by the claimer
            headers = {"X-API-Key": "legacy"} if caller == "legacy" else {"Authorization": f"Bearer {token}"}
            minted = client.get("/api/sse-token", headers=headers)
            if caller == "federation":
                assert minted.status_code == 403
                assert client.get("/api/events", headers=headers).status_code == 403
                return
            assert minted.status_code == 200
            stream_token = minted.json()["token"]
            response = client.get("/api/events", params={"token": stream_token, "principal_kind": "device"})
            assert response.status_code == 200
            kind = {"shared": "shared-operator-bearer", "agent": "agent-device",
                    "fleet": "fleet-service", "legacy": "legacy-api-key"}.get(caller, caller)
            assert _sse_data(response.text) == [[kind, caller in ("shared", "device"),
                                               "operator", "device" if caller == "device" else "full"]]
            if caller == "device":
                with monkeypatch.context() as clock:
                    clock.setattr(devices, "_now", lambda: time.time() + 31 * 86400)
                    clock.setattr(devices, "idle_ttl_days", lambda: 30)
                    assert client.get("/api/events", params={"token": stream_token}).status_code == 401
            if device:
                devices.revoke_device(device["id"])
                assert client.get("/api/events", params={"token": stream_token}).status_code == 401
    finally:
        for holder, value in zip((auth._BEARER, auth._FEDERATION, auth._FLEET, auth._API_KEY, auth._ALLOWED_ORIGINS), saved):
            holder[0] = value
