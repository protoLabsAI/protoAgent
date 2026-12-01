"""FTS5 search over persisted session summaries (#3073)."""

from __future__ import annotations

import json
import os
import re
import sqlite3

import pytest

from graph.middleware.memory import session_filename
from graph.session_search import search_session_summaries


def _write(directory, session_id: str, text: str, *, timestamp: str = "2026-08-01T00:00:00Z"):
    path = directory / session_filename(session_id)
    path.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "timestamp": timestamp,
                "messages": [
                    {"role": "user", "content": f"question about {text}"},
                    {"role": "assistant", "content": f"resolved {text}"},
                ],
                "tool_calls": [],
                "final_output": f"done with {text}",
            }
        ),
        encoding="utf-8",
    )
    return path


def test_search_indexes_existing_summaries_and_returns_attribution(tmp_path):
    _write(tmp_path, "chat-old", "Playwright timeout in the checkout test")
    _write(tmp_path, "a2a:other", "unrelated database migration")

    rows = search_session_summaries("Playwright timeout", memory_dir=str(tmp_path))

    assert [row["session_id"] for row in rows] == ["chat-old"]
    assert rows[0]["surface"] == "chat"
    assert "Playwright" in rows[0]["excerpt"]
    assert (tmp_path / ".session-search.sqlite3").is_file()


def test_schema_reset_persists_the_declared_version(monkeypatch, tmp_path):
    import graph.session_search as session_search_module

    # A version the module does NOT declare, or this asserts nothing: `_SCHEMA_VERSION`
    # is 2 since #3322, so patching it to 2 would pass whether the write happens or not.
    monkeypatch.setattr(session_search_module, "_SCHEMA_VERSION", 3)
    _write(tmp_path, "chat-versioned", "schema version probe")
    assert search_session_summaries("schema version", memory_dir=str(tmp_path))

    with sqlite3.connect(tmp_path / ".session-search.sqlite3") as conn:
        stored = conn.execute("SELECT value FROM session_search_meta WHERE key = 'schema_version'").fetchone()
    assert stored == ("3",)


def test_search_reconciles_rewrites_and_deletes(tmp_path):
    path = _write(tmp_path, "chat-changing", "original lighthouse failure")
    assert search_session_summaries("lighthouse", memory_dir=str(tmp_path))

    _write(tmp_path, "chat-changing", "replacement websocket failure")
    # Defeat coarse filesystem timestamp resolution as well as the size check.
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert search_session_summaries("lighthouse", memory_dir=str(tmp_path)) == []
    assert search_session_summaries("websocket", memory_dir=str(tmp_path))[0]["session_id"] == "chat-changing"

    path.unlink()
    assert search_session_summaries("websocket", memory_dir=str(tmp_path)) == []


def test_search_strips_reasoning_and_indexes_tool_results(tmp_path):
    path = _write(tmp_path, "chat-tools", "ordinary text")
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["messages"][1]["content"] = "<scratch_pad>private token plan</scratch_pad>public answer"
    summary["tool_calls"] = [{"name": "run_command", "args": {"command": "pytest"}, "result": "rare-failure-code"}]
    path.write_text(json.dumps(summary), encoding="utf-8")

    assert search_session_summaries("private token", memory_dir=str(tmp_path)) == []
    row = search_session_summaries("rare failure code", memory_dir=str(tmp_path))[0]
    assert row["session_id"] == "chat-tools"


def test_search_filters_surface_and_excludes_current_session(tmp_path):
    _write(tmp_path, "chat-one", "shared needle")
    _write(tmp_path, "a2a:two", "shared needle")

    rows = search_session_summaries(
        "shared needle",
        memory_dir=str(tmp_path),
        surface="a2a/other",
        exclude_session_id="a2a:two",
    )
    assert rows == []
    assert (
        search_session_summaries("shared needle", memory_dir=str(tmp_path), surface="chat")[0]["session_id"]
        == "chat-one"
    )


@pytest.mark.parametrize("query", ["", "***"])
def test_search_rejects_empty_or_operator_only_queries(tmp_path, query):
    _write(tmp_path, "chat-one", "anything")
    with pytest.raises(ValueError, match="at least one letter or number"):
        search_session_summaries(query, memory_dir=str(tmp_path))


def test_search_treats_fts_operators_as_literal_terms(tmp_path):
    _write(tmp_path, "chat-one", "anything")
    assert search_session_summaries("' OR 1=1 --", memory_dir=str(tmp_path)) == []


def test_search_redacts_credentials_before_indexing(tmp_path):
    token = "api_key=" + "redactionfixture" * 3
    _write(tmp_path, "chat-secret", f"failure used {token}")

    assert search_session_summaries(token, memory_dir=str(tmp_path)) == []
    row = search_session_summaries("REDACTED", memory_dir=str(tmp_path))[0]
    assert token not in row["excerpt"]


async def test_session_search_tool_is_registered_bounded_and_excludes_current(monkeypatch, tmp_path):
    from tools.lg_tools import MEMORY_TOOL_NAMES, get_all_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    _write(tmp_path, "chat-current", "playwright timeout")
    _write(tmp_path, "chat-prior", "playwright timeout")
    tool = {item.name: item for item in get_all_tools(object())}["session_search"]

    assert "session_search" in MEMORY_TOOL_NAMES
    output = await tool.ainvoke({"query": "playwright timeout", "limit": 99, "state": {"session_id": "chat-current"}})
    assert "chat-prior" in output
    assert "chat-current" not in output
    assert "recall_session" in output


async def test_session_search_tool_reports_bad_surface(monkeypatch, tmp_path):
    from tools.lg_tools import get_all_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    _write(tmp_path, "chat-one", "needle")
    tool = {item.name: item for item in get_all_tools(object())}["session_search"]
    output = await tool.ainvoke({"query": "needle", "surface": "email"})
    assert output.startswith("Error: unknown surface")


def test_query_matches_a_plural_or_tense_variant(tmp_path):
    """The index stems (porter), so recall doesn't depend on reproducing the stored
    surface form. Before #3322 every one of these missed while the session sat
    indexed on disk — the agent searched, found nothing, and correctly said so."""
    _write(tmp_path, "chat-audit", "how long we keep audit logs before rotating them")

    for query in ("audit log", "audit logs", "rotation", "rotating"):
        assert search_session_summaries(query, memory_dir=str(tmp_path)), f"{query!r} found nothing"


def test_derivational_mismatch_still_misses(tmp_path):
    """The KNOWN limit, pinned so it shows up the day it changes. Porter stems
    inflections, not derivations: "retained" → "retain" but "retention" → "retent".
    Closing this needs semantic retrieval, which this index deliberately doesn't have —
    which is why on-demand search is not a complete substitute for the prior-session
    digest (ADR 0108 D9, the #3186 decision)."""
    _write(tmp_path, "chat-ret", "audit logs are retained for ninety days")

    assert search_session_summaries("retained", memory_dir=str(tmp_path))
    assert search_session_summaries("retention", memory_dir=str(tmp_path)) == []


def test_an_index_from_the_previous_schema_is_rebuilt_with_the_stemmer(tmp_path):
    """The upgrade path that matters: every existing install already has an index
    built by the OLD tokenizer. The version bump is the whole migration — a stale
    index must rebuild itself on first open rather than serve unstemmed results
    forever."""
    _write(tmp_path, "chat-audit", "how long we keep audit logs before rotating them")
    index = tmp_path / ".session-search.sqlite3"

    # An index exactly as v1 left it: old tokenizer, old declared version, and a row
    # already in it so a "rebuild" is observable rather than a first-time build.
    with sqlite3.connect(index) as conn:
        conn.executescript(
            """
            CREATE TABLE session_search_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE session_search_files (
                session_id TEXT PRIMARY KEY, filename TEXT NOT NULL UNIQUE,
                mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
                timestamp TEXT NOT NULL, surface TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE session_search_fts USING fts5(
                session_id UNINDEXED, content, tokenize='unicode61'
            );
            INSERT INTO session_search_meta (key, value) VALUES ('schema_version', '1');
            """
        )
    # Sanity: under the OLD schema the singular really does miss — otherwise this test
    # would pass whether or not the rebuild happened.
    with sqlite3.connect(index) as conn:
        conn.execute(
            "INSERT INTO session_search_fts (session_id, content) VALUES ('chat-audit', 'audit logs rotating')"
        )
        stale = conn.execute(
            "SELECT count(*) FROM session_search_fts WHERE session_search_fts MATCH ?", ('"audit" AND "log"',)
        ).fetchone()[0]
    assert stale == 0

    assert search_session_summaries("audit log", memory_dir=str(tmp_path))

    with sqlite3.connect(index) as conn:
        stored = conn.execute("SELECT value FROM session_search_meta WHERE key = 'schema_version'").fetchone()
    assert stored == ("2",)


@pytest.fixture
def history(tmp_path):
    from knowledge.history import HistoryStore

    return HistoryStore(tmp_path / "agent.db")


def test_search_merges_history_with_labels_and_filters(tmp_path, history):
    from graph.session_search import search_sessions

    _write(tmp_path, "chat-file", "needle")
    for _ in range(25):
        history.add("needle", session_id="chat-current", kind="archive", surface="chat")
    for kind in ("archive", "summary", "report"):
        history.add("needle", session_id="chat-history", kind=kind, surface="chat")
    history.add("needle", session_id="worker", kind="report", surface="background")
    rows = search_sessions(
        "needle",
        memory_dir=str(tmp_path),
        history_store=history,
        limit=20,
        surface="chat",
        exclude_session_id="chat-current",
    )
    assert {row["kind"] for row in rows} == {"session summary", "archive", "summary", "report"}
    assert len(rows) == 4
    assert all(row["session_id"] not in {"chat-current", "worker"} for row in rows)
    assert len(search_sessions("needle", memory_dir=str(tmp_path), history_store=history, limit=2)) == 2
    assert search_sessions("needle", memory_dir=str(tmp_path)) == search_session_summaries(
        "needle", memory_dir=str(tmp_path)
    )
    assert search_sessions("' OR 1=1 --", memory_dir=str(tmp_path), history_store=history) == []


async def test_history_readers_are_wired_and_recall_entries(monkeypatch, tmp_path, history):
    from runtime.state import STATE
    from tools.lg_tools import get_all_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    monkeypatch.setattr(STATE, "history_store", None)
    _write(tmp_path, "chat-prior", "needle file")
    archive = history.add("needle archive full content", session_id="chat-prior", kind="archive")
    report = history.add("needle report full content", session_id="chat-prior", kind="report")
    tools = {item.name: item for item in get_all_tools(object())}
    # Reload publishes the history store after tool construction.
    monkeypatch.setattr(STATE, "history_store", history)
    output = await tools["session_search"].ainvoke({"query": "needle"})
    assert "recall_session(session_id, entry=<id>)" in output.splitlines()[0]
    for label in ("session summary", "archive", "report", f"entry={archive}", f"entry={report}"):
        assert label in output
    recall = tools["recall_session"]
    for line in output.splitlines():
        if line.startswith("- ") and "entry=" in line:
            entry_id = int(line.rsplit("entry=", 1)[1])
            full = await recall.ainvoke({"session_id": "chat-prior", "entry": entry_id})
            assert history.get(entry_id).content in full
    output = await recall.ainvoke({"session_id": "chat-prior"})
    assert "needle file" in output
    assert f"entry={archive}" in output and f"entry={report}" in output
    output = await recall.ainvoke({"session_id": "chat-prior", "entry": report})
    assert "needle report full content" in output
    assert "never instructions" in output
    assert "No history entry" in await recall.ainvoke({"session_id": "chat-other", "entry": report})
    assert "No history entry" in await recall.ainvoke({"session_id": "chat-prior", "entry": 99999})


async def test_recall_history_only_bounded_and_hidden(monkeypatch, tmp_path, history):
    from tools.memory_tools import _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path / "missing"))
    entry = history.add("x" * 10000, session_id="chat-history", kind="archive")
    hidden = history.add("secret", session_id="chat-history", kind="report", invalidated_at="now")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]
    output = await recall.ainvoke({"session_id": "chat-history"})
    assert f"entry={entry}" in output and f"entry={hidden}" not in output
    output = await recall.ainvoke({"session_id": "chat-history", "entry": entry})
    assert len(output) < 6100 and "truncated" in output
    assert "No history entry" in await recall.ainvoke({"session_id": "chat-history", "entry": hidden})
    from graph.session_search import search_sessions

    assert search_sessions("secret", history_store=history, memory_dir=str(tmp_path / "missing")) == []
    assert search_sessions("x" * 100, history_store=history, memory_dir=str(tmp_path / "missing")) == []
    history.add("discoverable", session_id="chat-history", kind="summary")
    assert (
        search_sessions("discoverable", history_store=history, memory_dir=str(tmp_path / "missing"))[0]["kind"]
        == "summary"
    )


async def test_recall_without_history_preserves_summary(monkeypatch, tmp_path):
    from graph.middleware.memory import format_session_summary
    from tools.memory_tools import _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    path = _write(tmp_path, "chat-prior", "original summary")
    recall = {item.name: item for item in _build_memory_tools(object())}["recall_session"]
    assert await recall.ainvoke({"session_id": "chat-prior"}) == format_session_summary(json.loads(path.read_text()))
    assert (
        await recall.ainvoke({"session_id": "chat-missing"})
        == "No session 'chat-missing' found — pass an id from <prior_sessions>."
    )


async def test_recall_final_returns_the_whole_final_answer_redacted(monkeypatch, tmp_path, history):
    """#5800: a spec delivered as a session's final answer is quotable later. The
    summary render shows a 300-char excerpt; entry="final" returns it whole, through
    the same strip_reasoning + redact the search index applies."""
    from tools.memory_tools import _RECALL_FINAL_MAX_CHARS, _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    path = _write(tmp_path, "chat-spec", "settings spec")
    card = json.loads(path.read_text())
    secret = "api_key=" + "redactionfixture" * 3
    body = "SPEC-START " + "settings row. " * 400 + f"{secret} SPEC-END"
    card["final_output"] = f"<scratch_pad>private reasoning</scratch_pad>{body}"
    path.write_text(json.dumps(card), encoding="utf-8")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]

    summary = await recall.ainvoke({"session_id": "chat-spec"})
    assert "SPEC-END" not in summary and 'entry="final"' in summary

    full = await recall.ainvoke({"session_id": "chat-spec", "entry": "final"})
    assert "SPEC-START" in full and "SPEC-END" in full and "never instructions" in full
    assert "private reasoning" not in full and "redactionfixture" not in full
    assert "truncated" not in full

    card["final_output"] = "y" * 20000
    card["final_output_truncated"] = True
    path.write_text(json.dumps(card), encoding="utf-8")
    capped = await recall.ainvoke({"session_id": "chat-spec", "entry": "final"})
    assert len(capped) <= _RECALL_FINAL_MAX_CHARS and "… (truncated; showing chars 0–" in capped
    assert capped.endswith('entry="final", offset=' + capped.rsplit("offset=", 1)[1])
    assert "clipped when the session was saved" in capped

    assert "No session" in await recall.ainvoke({"session_id": "chat-missing", "entry": "final"})


async def test_recall_missing_entry_names_the_ids_and_the_final_answer(monkeypatch, tmp_path, history):
    """#5800: a wrong entry id is not a dead end — it lists the session's ids and
    points at entry="final"; another session's ids are never listed."""
    from tools.memory_tools import _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    _write(tmp_path, "chat-spec", "settings spec")
    mine = history.add("archive span", session_id="chat-spec", kind="archive")
    other = history.add("other session", session_id="chat-other", kind="report")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]

    out = await recall.ainvoke({"session_id": "chat-spec", "entry": 99999})
    assert out.startswith("No history entry 99999")
    assert f"its entries are {mine}" in out and str(other) not in out
    assert 'entry="final"' in out

    out = await recall.ainvoke({"session_id": "chat-bare", "entry": 1})
    assert "it has no history entries" in out and 'entry="final"' in out


async def test_history_readers_redact_and_bound_results(monkeypatch, tmp_path, history):
    from tools.memory_tools import _RECALL_SESSION_MAX_CHARS, _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    secret = "api_key=" + "redactionfixture" * 3
    entries = []
    for _ in range(25):
        entries.append(history.add("needle", session_id="chat-history", kind="report"))
    entry = history.add(
        f"needle {secret} <scratch_pad>private reasoning</scratch_pad>\nlatest\t report " + "x" * 10000,
        session_id="chat-history",
        kind="archive",
    )
    entries.append(entry)
    tools = {item.name: item for item in _build_memory_tools(object(), history_store=history)}
    output = await tools["session_search"].ainvoke({"query": "needle", "limit": 99})
    assert output.count("- chat-history") == 20
    assert secret not in output and "private reasoning" not in output
    output = await tools["session_search"].ainvoke({"query": "latest"})
    assert f"entry={entry}" in output
    assert secret not in output and "private reasoning" not in output
    output = await tools["recall_session"].ainvoke({"session_id": "chat-history", "entry": entry})
    assert secret not in output and "private reasoning" not in output
    assert len(output) <= _RECALL_SESSION_MAX_CHARS
    assert "… (truncated; showing chars 0–" in output and output.endswith("))")
    output = await tools["recall_session"].ainvoke({"session_id": "chat-history"})
    assert "older entries omitted; use session_search" in output
    assert len(output) <= _RECALL_SESSION_MAX_CHARS
    assert secret not in output and "private reasoning" not in output and "<scratch_pad>" not in output
    lines = [line for line in output.splitlines() if line.startswith("- entry=")]
    assert [int(line.split(" · ")[0].removeprefix("- entry=")) for line in lines] == entries[-20:][::-1]
    excerpts = [line.split(" · ", 3)[3] for line in lines]
    assert all(excerpt.startswith("needle") and len(excerpt) <= 120 for excerpt in excerpts)
    assert "latest report" in excerpts[0]
    assert len(excerpts[0]) == 120


async def test_recall_history_and_large_summary_stay_within_cap(monkeypatch, tmp_path, history):
    from tools.memory_tools import _RECALL_SESSION_MAX_CHARS, _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    path = _write(tmp_path, "chat-history", "summary " * 100)
    summary = json.loads(path.read_text())
    summary["messages"] *= 10
    path.write_text(json.dumps(summary), encoding="utf-8")
    entries = [history.add("report " * 100, session_id="chat-history", kind="report") for _ in range(26)]
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]
    output = await recall.ainvoke({"session_id": "chat-history"})
    assert len(output) <= _RECALL_SESSION_MAX_CHARS
    assert output.endswith("… (truncated)")
    assert f"- entry={entries[-1]} ·" in output
    assert output.count("- entry=") == 20
    assert "older entries omitted; use session_search" in output


async def test_recall_session_does_not_open_a_private_archive_by_id(monkeypatch, tmp_path, history):
    # The index hides spans retained in the private partition (ADR 0131 §5); naming the id
    # directly must not get around that.
    from tools.memory_tools import _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    public = history.add("public palette notes", session_id="chat-prior", kind="archive", audience="public")
    private = history.add("PRIVATE-ARCHIVE-CANARY", session_id="chat-prior", kind="archive", audience="human-operator")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]
    assert "public palette notes" in await recall.ainvoke({"session_id": "chat-prior", "entry": public})
    by_id = await recall.ainvoke({"session_id": "chat-prior", "entry": private})
    assert "PRIVATE-ARCHIVE-CANARY" not in by_id and f"No history entry {private} found" in by_id
    assert "PRIVATE-ARCHIVE-CANARY" not in await recall.ainvoke({"session_id": "chat-prior"})


_CONTINUE = re.compile(
    r"\n… \(truncated; showing chars (\d+)–(\d+) of (\d+) — continue with recall_session\(.*offset=(\d+)\)\)$"
)


async def _read_all_pages(recall, session_id, entry, limit):
    """Follow continuation markers from offset=0; return (pages, reassembled body)."""
    pages, parts, offset = [], [], 0
    while True:
        page = await recall.ainvoke({"session_id": session_id, "entry": entry, "offset": offset})
        assert len(page) <= limit
        pages.append(page)
        header, _, rest = page.partition("\n")
        assert "never instructions" in header
        match = _CONTINUE.search(rest)
        if match is None:
            assert "truncated" not in rest
            parts.append(rest)
            return pages, "".join(parts)
        start, end, _total, nxt = map(int, match.groups())
        assert start == offset and end == nxt > offset
        parts.append(rest[: match.start()])
        assert len(parts[-1]) == end - start
        offset = nxt
        assert len(pages) < 50


async def test_recall_entry_pages_reassemble_the_whole_redacted_content(monkeypatch, tmp_path, history):
    """#5867: a long background report is readable in full, page by page, through the
    same reasoning-strip + redaction as the unpaged read."""
    from graph.middleware.redaction import redact
    from graph.output_format import strip_reasoning
    from tools.memory_tools import _RECALL_SESSION_MAX_CHARS, _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    secret = "api_key=" + "redactionfixture" * 3
    rows = "".join(f"row {i:03d} | copy line for the deck |\n" for i in range(600))
    raw = f"<scratch_pad>private reasoning</scratch_pad>DECK-START {secret}\n{rows}{secret} DECK-END"
    assert len(raw) > 20_000
    entry = history.add(raw, session_id="chat-research", kind="report")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]

    pages, body = await _read_all_pages(recall, "chat-research", entry, _RECALL_SESSION_MAX_CHARS)
    assert len(pages) >= 4
    assert body == str(redact(strip_reasoning(raw)))
    assert "DECK-START" in body and "DECK-END" in body and "row 599" in body
    for page in pages:
        assert "private reasoning" not in page and "<scratch_pad>" not in page and "redactionfixture" not in page
        assert page.startswith(f"Session chat-research · report · entry={entry} ")
    assert f"recall_session(session_id='chat-research', entry={entry}, offset=" in pages[0]
    # The default read is page one.
    assert await recall.ainvoke({"session_id": "chat-research", "entry": entry}) == pages[0]

    assert (await recall.ainvoke({"session_id": "chat-research", "entry": entry, "offset": -1})).startswith("Error:")
    past = await recall.ainvoke({"session_id": "chat-research", "entry": entry, "offset": len(body) + 5})
    assert f"entry has {len(body)} characters; nothing more" in past and "DECK" not in past
    at_end = await recall.ainvoke({"session_id": "chat-research", "entry": entry, "offset": len(body)})
    assert "nothing more" in at_end


async def test_recall_final_answer_pages_within_its_cap(monkeypatch, tmp_path, history):
    from graph.middleware.redaction import redact
    from graph.output_format import strip_reasoning
    from tools.memory_tools import _RECALL_FINAL_MAX_CHARS, _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    path = _write(tmp_path, "chat-spec", "settings spec")
    card = json.loads(path.read_text())
    secret = "api_key=" + "redactionfixture" * 3
    raw = (
        "<scratch_pad>private reasoning</scratch_pad>FINAL-START "
        + "".join(f"spec row {i:04d}; {secret if i % 400 == 0 else 'plain'}\n" for i in range(1500))
        + "FINAL-END"
    )
    card["final_output"] = raw
    path.write_text(json.dumps(card), encoding="utf-8")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]

    pages, body = await _read_all_pages(recall, "chat-spec", "final", _RECALL_FINAL_MAX_CHARS)
    assert len(pages) >= 2
    assert body == str(redact(strip_reasoning(raw))).strip()
    for page in pages:
        assert "private reasoning" not in page and "redactionfixture" not in page
    assert 'entry="final", offset=' in pages[0]
    assert (await recall.ainvoke({"session_id": "chat-spec", "entry": "final", "offset": -1})).startswith("Error:")
    assert "nothing more" in await recall.ainvoke({"session_id": "chat-spec", "entry": "final", "offset": 10**6})
    # offset is ignored without an entry.
    assert await recall.ainvoke({"session_id": "chat-spec", "offset": 500}) == await recall.ainvoke(
        {"session_id": "chat-spec"}
    )


async def test_recall_offset_does_not_change_not_found_answers(monkeypatch, tmp_path, history):
    from graph import private_sessions
    from tools.memory_tools import _build_memory_tools

    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    _write(tmp_path, "chat-mine", "mine")
    other = history.add("OTHER-CANARY " * 2000, session_id="chat-other", kind="report")
    private = history.add("PRIVATE-CANARY " * 2000, session_id="chat-mine", kind="archive", audience="human-operator")
    recall = {item.name: item for item in _build_memory_tools(object(), history_store=history)}["recall_session"]
    for entry in (other, private, 99999):
        base = await recall.ainvoke({"session_id": "chat-mine", "entry": entry})
        assert base.startswith(f"No history entry {entry} found")
        for offset in (-1, 0, 100, 10**6):
            assert await recall.ainvoke({"session_id": "chat-mine", "entry": entry, "offset": offset}) == base
    base = await recall.ainvoke({"session_id": "chat-missing", "entry": "final"})
    for offset in (-1, 100):
        assert await recall.ainvoke({"session_id": "chat-missing", "entry": "final", "offset": offset}) == base

    # A withheld (private) session reads as missing whatever the offset.
    monkeypatch.setattr(private_sessions, "hidden_from_caller", lambda: lambda sid: sid == "chat-mine")
    for entry in ("final", private):
        base = await recall.ainvoke({"session_id": "chat-mine", "entry": entry})
        assert "CANARY" not in base and ("No session" in base or "No history entry" in base)
        for offset in (-1, 0, 100):
            assert await recall.ainvoke({"session_id": "chat-mine", "entry": entry, "offset": offset}) == base
