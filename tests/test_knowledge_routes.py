"""Knowledge + playbooks routes (ADR 0023 phase 3 extraction) — registrar wires
the console's read-only Knowledge surface and degrades when a store is off."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from operator_api.knowledge_routes import _knowledge_row, register_knowledge_routes


def _client(monkeypatch, *, knowledge=None, skills=None):
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "knowledge_store", knowledge, raising=False)
    monkeypatch.setattr(rs.STATE, "skills_index", skills, raising=False)
    app = FastAPI()
    register_knowledge_routes(app)
    return TestClient(app)


def test_disabled_when_stores_off(monkeypatch):
    c = _client(monkeypatch)
    assert c.get("/api/knowledge/search").json()["enabled"] is False
    assert c.get("/api/playbooks").json() == {"enabled": False, "playbooks": []}
    assert c.delete("/api/playbooks/1").json() == {"enabled": False, "deleted": False}


def test_knowledge_search_and_browse(monkeypatch):
    class _KS:
        def search(self, q, k=30, domain=None):
            return [{"id": 1, "heading": "H", "content": "C"}]

        def list_chunks(self, domain=None, limit=30):
            class _C:
                def as_dict(self_inner):
                    return {"id": 2, "content": "recent"}

            return [_C()]

        def stats(self):
            return {"chunks": 2}

    c = _client(monkeypatch, knowledge=_KS())
    hit = c.get("/api/knowledge/search?q=foo").json()
    assert hit["enabled"] and hit["results"][0]["id"] == 1 and hit["stats"] == {"chunks": 2}
    browse = c.get("/api/knowledge/search").json()  # empty q -> recent chunks
    assert browse["results"][0]["id"] == 2


# ── prefix (type-ahead) search, #3293 ─────────────────────────────────────────


def test_prefix_is_opt_in_and_forwarded(monkeypatch):
    """The ⌘K palette asks for a prefix term; everyone else gets the settled query they
    always got. The kwarg must reach the store ONLY when the request asked for it."""
    seen: list[dict] = []

    class _KS:
        def search(self, q, k=30, domain=None, **kw):
            seen.append(kw)
            return []

        def stats(self):
            return {}

    c = _client(monkeypatch, knowledge=_KS())
    c.get("/api/knowledge/search?q=postg")
    assert seen[-1] == {}, "an ordinary search must not be silently broadened"
    c.get("/api/knowledge/search?q=postg&prefix=1")
    assert seen[-1] == {"prefix": True}


def test_prefix_degrades_on_a_backend_that_predates_it(monkeypatch):
    """A custom ``KnowledgeBackend`` only has to accept query/k/domain. The route wraps
    search in a bare ``except Exception`` that returns NOTHING, so an un-retried TypeError
    would make every palette keystroke report an EMPTY store rather than an old one."""

    class _Legacy:
        def search(self, q, k=30, domain=None):  # no **kwargs: the Protocol's minimum
            return [{"id": 7, "heading": "Postgres tuning", "content": "C"}]

        def stats(self):
            return {}

    c = _client(monkeypatch, knowledge=_Legacy())
    body = c.get("/api/knowledge/search?q=postgres&prefix=1").json()
    assert [r["id"] for r in body["results"]] == [7]


def test_a_narrowing_filter_is_never_dropped_to_get_rows(monkeypatch):
    """Only ``prefix`` degrades. ``review_state`` is the inspector's "pending" queue —
    re-running without it would hand back rows the operator excluded and present them as
    the filtered set, which is worse than the empty list the caller already handles."""

    class _NoFilters:
        def search(self, q, k=30, domain=None):
            raise AssertionError("must not be retried without review_state")

        def stats(self):
            return {}

    c = _client(monkeypatch, knowledge=_NoFilters())
    body = c.get("/api/knowledge/search?q=x&review_state=pending").json()
    assert body["enabled"] and body["results"] == []


# ── chunk CRUD (operator curation) ────────────────────────────────────────────
class _CrudKS:
    """Backend double tracking add/delete calls (the ADR 0031 protocol surface)."""

    def __init__(self, *, next_id=7, delete_ok=True):
        self.next_id = next_id
        self.delete_ok = delete_ok
        self.added: list[tuple] = []
        self.deleted: list[int] = []

    def add_chunk(self, content, domain="general", **kwargs):
        self.added.append((content, domain, kwargs))
        return self.next_id

    def delete_by_id(self, chunk_id):
        self.deleted.append(chunk_id)
        return self.delete_ok


def test_chunk_add(monkeypatch):
    ks = _CrudKS()
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/chunks", json={"content": "fact", "domain": "ops", "heading": "H"}).json()
    # A backend with only add_chunk (the ADR 0031 surface, no add_document) gets
    # the un-chunked fallback: one write, id echoed in both `id` and `ids`.
    assert body == {"enabled": True, "id": 7, "ids": [7]}
    content, domain, kwargs = ks.added[0]
    assert (content, domain) == ("fact", "ops")
    # heading/source ride kwargs ONLY — the protocol guarantees nothing else positionally
    assert kwargs["heading"] == "H" and kwargs["source_type"] == "operator"


def test_chunk_add_requires_content(monkeypatch):
    c = _client(monkeypatch, knowledge=_CrudKS())
    assert c.post("/api/knowledge/chunks", json={"content": "  "}).status_code == 400


def test_chunk_update_adds_revision_before_deleting_old(monkeypatch):
    ks = _CrudKS(next_id=9)
    c = _client(monkeypatch, knowledge=ks)
    body = c.put("/api/knowledge/chunks/3", json={"content": "fixed fact"}).json()
    assert body == {"enabled": True, "id": 9, "replaced": True}
    assert ks.added and ks.deleted == [3]


def test_chunk_update_keeps_old_row_when_add_fails(monkeypatch):
    ks = _CrudKS()
    ks.add_chunk = lambda *a, **k: None  # store rejects the revision
    c = _client(monkeypatch, knowledge=ks)
    assert c.put("/api/knowledge/chunks/3", json={"content": "x"}).status_code == 400
    assert ks.deleted == []  # the original survives


class _CrudKSWithRows(_CrudKS):
    """A CRUD backend that can also return the current row (``get_chunk``), so the
    update route can decide whether an edit keeps the chunk's existing collection."""

    def __init__(self, rows, **kw):
        super().__init__(**kw)
        self.rows = rows  # chunk_id -> stored row dict

    def get_chunk(self, chunk_id):
        return self.rows.get(chunk_id)


def test_chunk_edit_keeps_existing_collection_on_content_only_edit(monkeypatch):
    # A legacy row whose collection ("A") differs from its domain ("B"): a content-only
    # edit must NOT relabel it to the domain — the chunk stays in collection "A".
    ks = _CrudKSWithRows({3: {"domain": "B", "collection": "A"}}, next_id=9)
    c = _client(monkeypatch, knowledge=ks)
    assert c.put("/api/knowledge/chunks/3", json={"content": "fixed fact"}).json()["id"] == 9
    _content, domain, kwargs = ks.added[-1]
    assert domain == "B"  # the domain rides along unchanged
    assert kwargs["collection"] == "A"  # collection kept, not overwritten with the domain


def test_chunk_edit_moves_collection_on_explicit_domain_change(monkeypatch):
    # An explicit domain change re-points the collection to the new domain, so the edit
    # doesn't strand the chunk in its former bucket.
    ks = _CrudKSWithRows({3: {"domain": "B", "collection": "A"}}, next_id=9)
    c = _client(monkeypatch, knowledge=ks)
    c.put("/api/knowledge/chunks/3", json={"content": "x", "domain": "C"})
    _content, domain, kwargs = ks.added[-1]
    assert domain == "C" and kwargs["collection"] == "C"


def test_chunk_edit_backfills_null_collection_from_domain(monkeypatch):
    # A pre-backfill row with a NULL collection falls back to the domain, exactly as the
    # add/ingest routes stamp it (collection = domain).
    ks = _CrudKSWithRows({3: {"domain": "D", "collection": None}}, next_id=9)
    c = _client(monkeypatch, knowledge=ks)
    c.put("/api/knowledge/chunks/3", json={"content": "x"})
    _content, domain, kwargs = ks.added[-1]
    assert domain == "D" and kwargs["collection"] == "D"


def test_chunk_delete(monkeypatch):
    ks = _CrudKS()
    c = _client(monkeypatch, knowledge=ks)
    assert c.delete("/api/knowledge/chunks/4").json() == {"enabled": True, "deleted": True}
    assert ks.deleted == [4]


def test_chunk_crud_disabled_without_store(monkeypatch):
    c = _client(monkeypatch)
    assert c.post("/api/knowledge/chunks", json={"content": "x"}).json()["enabled"] is False
    assert c.delete("/api/knowledge/chunks/1").json() == {"enabled": False, "deleted": False}


# ── bulk delete/restore by source (reversible soft delete, #1770) ─────────────
class _SourceKS:
    """Backend double for the bulk delete-by-source lifecycle: soft
    invalidate/restore by source + the opportunistic grace sweep."""

    def __init__(self, *, invalidated=3, restored=3):
        self.invalidated = invalidated
        self.restored = restored
        self.invalidate_calls: list[str] = []
        self.restore_calls: list[str] = []
        self.purge_calls: list[int] = []
        self.purge_returns = 0

    def invalidate_by_source(self, source):
        self.invalidate_calls.append(source)
        return self.invalidated

    def restore_by_source(self, source):
        self.restore_calls.append(source)
        return self.restored

    def purge_invalidated(self, older_than_seconds=0):
        self.purge_calls.append(older_than_seconds)
        return self.purge_returns


def test_delete_by_source_soft_deletes_and_sweeps(monkeypatch):
    ks = _SourceKS(invalidated=3)
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/delete-by-source", json={"source": "Hiking with Kevin"}).json()
    assert body == {"enabled": True, "deleted": 3}
    assert ks.invalidate_calls == ["Hiking with Kevin"]
    # The opportunistic grace sweep ran with a positive recovery window before the
    # invalidate (AC4 — past-grace rows become permanent).
    assert ks.purge_calls and ks.purge_calls[0] > 0


def test_restore_by_source(monkeypatch):
    ks = _SourceKS(restored=3)
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/restore-by-source", json={"source": "Hiking with Kevin"}).json()
    assert body == {"enabled": True, "restored": 3}
    assert ks.restore_calls == ["Hiking with Kevin"]


def test_delete_by_source_requires_source(monkeypatch):
    c = _client(monkeypatch, knowledge=_SourceKS())
    assert c.post("/api/knowledge/delete-by-source", json={"source": "   "}).status_code == 400
    assert c.post("/api/knowledge/restore-by-source", json={}).status_code == 400


def test_delete_by_source_disabled_without_store(monkeypatch):
    c = _client(monkeypatch)
    assert c.post("/api/knowledge/delete-by-source", json={"source": "x"}).json() == {
        "enabled": False,
        "deleted": 0,
    }
    assert c.post("/api/knowledge/restore-by-source", json={"source": "x"}).json() == {
        "enabled": False,
        "restored": 0,
    }


def test_delete_by_source_backend_without_capability_no_ops(monkeypatch):
    """A plugin backend that never implemented the lifecycle degrades to a 0-count
    hint instead of 500ing (getattr guard, mirrors purge_domain)."""
    c = _client(monkeypatch, knowledge=_CrudKS())  # only add/delete_by_id
    d = c.post("/api/knowledge/delete-by-source", json={"source": "x"}).json()
    assert d["enabled"] is True and d["deleted"] == 0 and "error" in d
    r = c.post("/api/knowledge/restore-by-source", json={"source": "x"}).json()
    assert r["enabled"] is True and r["restored"] == 0 and "error" in r


def test_delete_by_source_end_to_end_on_real_store(monkeypatch, tmp_path):
    """The real KnowledgeStore: a bulk delete hides the whole source from browse,
    and restore brings every chunk back — the console's optimistic-remove + Undo."""
    from knowledge.store import KnowledgeStore

    store = KnowledgeStore(str(tmp_path / "k.db"))
    for i in range(3):
        store.add_chunk(f"hiking tip {i}", domain="media", source="Hiking with Kevin")
    store.add_chunk("unrelated fact", domain="general", source="daily-log")
    c = _client(monkeypatch, knowledge=store)

    assert c.post("/api/knowledge/delete-by-source", json={"source": "Hiking with Kevin"}).json() == {
        "enabled": True,
        "deleted": 3,
    }
    rows = c.get("/api/knowledge/search?q=").json()["results"]
    sources = [r["source"] for r in rows]
    assert "Hiking with Kevin" not in sources and "daily-log" in sources  # only the group left recall

    assert c.post("/api/knowledge/restore-by-source", json={"source": "Hiking with Kevin"}).json() == {
        "enabled": True,
        "restored": 3,
    }
    rows = c.get("/api/knowledge/search?q=").json()["results"]
    assert sum(1 for r in rows if r["source"] == "Hiking with Kevin") == 3  # all back


def test_playbooks_sorted_pinned_first(monkeypatch):
    class _SK:
        def all_skills(self):
            return [
                {"id": 1, "source": "emitted", "confidence": 0.9, "prompt_template": "big"},
                {"id": 2, "source": "disk", "confidence": 0.1, "prompt_template": "big"},
            ]

    c = _client(monkeypatch, skills=_SK())
    pb = c.get("/api/playbooks").json()
    assert pb["enabled"] and [p["id"] for p in pb["playbooks"]] == [2, 1]  # disk pinned first
    assert "prompt_template" not in pb["playbooks"][0]  # stripped from list payload


def test_knowledge_row_preview_fallback():
    row = _knowledge_row({"heading": "Title", "content": "Body text"})
    assert row["preview"] == "Title: Body text" and row["domain"] == "general"


def test_playbooks_tier_passthrough(monkeypatch):
    """A layered index tags each skill with its tier (private|commons); the list
    payload must carry it so the surface can badge + gate Promote."""

    class _Layered:
        def all_skills(self):
            return [
                {
                    "id": 1,
                    "name": "a",
                    "source": "emitted",
                    "confidence": 0.5,
                    "tier": "private",
                    "prompt_template": "x",
                },
                {
                    "id": 1,
                    "name": "b",
                    "source": "promoted",
                    "confidence": 0.9,
                    "tier": "commons",
                    "prompt_template": "x",
                },
            ]

    c = _client(monkeypatch, skills=_Layered())
    pb = c.get("/api/playbooks").json()["playbooks"]
    assert {p["name"]: p["tier"] for p in pb} == {"a": "private", "b": "commons"}


def test_promote_route_layered(monkeypatch):
    """POST .../promote resolves the private skill by id and lifts it to the commons.
    The id is the private-DB rowid, so a commons row sharing that id is never picked."""
    promoted: list[str] = []

    class _Layered:
        def all_skills(self):
            return [
                {"id": 7, "name": "private-skill", "tier": "private"},
                {"id": 7, "name": "commons-skill", "tier": "commons"},
            ]

        def promote(self, name):
            promoted.append(name)
            return True

    c = _client(monkeypatch, skills=_Layered())
    r = c.post("/api/playbooks/7/promote").json()
    assert r == {"enabled": True, "promoted": True, "name": "private-skill"}
    assert promoted == ["private-skill"]  # the commons row with the same id was not promoted


def test_promote_route_unsupported_in_scoped_mode(monkeypatch):
    """A plain (non-layered) index has no commons to promote into — the route
    explains rather than 500s."""

    class _Plain:
        def all_skills(self):
            return [{"id": 1, "name": "a"}]

    c = _client(monkeypatch, skills=_Plain())
    r = c.post("/api/playbooks/1/promote").json()
    assert r["enabled"] is True and r["promoted"] is False and "layered" in r["error"]


def test_promote_route_disabled(monkeypatch):
    c = _client(monkeypatch)  # no skills index
    assert c.post("/api/playbooks/1/promote").json() == {"enabled": False, "promoted": False}


# ── document ingestion (/api/knowledge/ingest) ────────────────────────────────
class _IngestKS:
    """Store double exposing add_document (returns N ids to mimic chunking)."""

    def __init__(self):
        self.docs = []

    def add_document(self, content, **kw):
        self.docs.append((content, kw))
        return [101, 102]  # pretend it split into 2 chunks


def test_ingest_text(monkeypatch):
    ks = _IngestKS()
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/ingest", data={"text": "a pasted note body", "title": "My Note"}).json()
    assert body["enabled"] is True
    assert body["ids"] == [101, 102] and body["chunks"] == 2
    assert body["source_type"] == "text" and body["title"] == "My Note"
    content, kw = ks.docs[0]
    assert content == "a pasted note body" and kw["heading"] == "My Note"


def test_ingest_file_upload(monkeypatch):
    ks = _IngestKS()
    c = _client(monkeypatch, knowledge=ks)
    files = {"file": ("notes.md", b"# Heading\n\nsome body text", "text/markdown")}
    body = c.post("/api/knowledge/ingest", files=files).json()
    assert body["enabled"] is True and body["source_type"] == "markdown"
    assert ks.docs[0][1]["source"] == "notes.md"


def test_ingest_url(monkeypatch):
    ks = _IngestKS()
    # Patch the engine so no network: the route imports extract_url from `ingestion`.
    import ingestion
    from ingestion import ExtractResult

    monkeypatch.setattr(
        ingestion,
        "extract_url",
        lambda u, **kw: ExtractResult(text="fetched article body" * 10, title="Article", source_type="html"),
    )
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/ingest", data={"url": "https://example.com/post"}).json()
    assert body["enabled"] is True and body["source_type"] == "html"
    assert ks.docs[0][1]["source"] == "https://example.com/post"


def test_ingest_requires_a_source(monkeypatch):
    c = _client(monkeypatch, knowledge=_IngestKS())
    assert c.post("/api/knowledge/ingest", data={}).status_code == 400


def test_ingest_unsupported_type_returns_415(monkeypatch):
    c = _client(monkeypatch, knowledge=_IngestKS())
    files = {"file": ("blob.bin", b"\x00\x01\x02\x03", "application/octet-stream")}
    assert c.post("/api/knowledge/ingest", files=files).status_code == 415


def test_ingest_disabled_when_store_off(monkeypatch):
    c = _client(monkeypatch)  # no knowledge store
    assert c.post("/api/knowledge/ingest", data={"text": "x"}).json() == {"enabled": False, "ids": []}


def test_ingest_audio_without_transcribe_model_returns_501(monkeypatch):
    """Audio upload with no transcribe model configured (graph_config=None →
    transcribe fn None) → the engine's MissingDependency maps to 501."""
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "graph_config", None, raising=False)
    c = _client(monkeypatch, knowledge=_IngestKS())
    files = {"file": ("clip.mp3", b"\x00\x01audio", "audio/mpeg")}
    assert c.post("/api/knowledge/ingest", files=files).status_code == 501


# ── ingest preview (/api/knowledge/ingest/preview) — dry-run, persists nothing ─
def test_ingest_preview_text_persists_nothing(monkeypatch):
    ks = _IngestKS()
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/ingest/preview", data={"text": "a pasted note body", "title": "My Note"}).json()
    assert body["enabled"] is True
    assert body["chunks"] == 1 and body["chars"] == len("a pasted note body")
    assert body["approx_tokens"] >= 1
    assert body["source_type"] == "text" and body["title"] == "My Note"
    assert body["snippet"] == "a pasted note body" and body["truncated"] is False
    # The whole point: preview writes nothing to the store.
    assert ks.docs == []


def test_ingest_preview_file_upload_no_persist(monkeypatch):
    ks = _IngestKS()
    c = _client(monkeypatch, knowledge=ks)
    files = {"file": ("notes.md", b"# Heading\n\nsome body text", "text/markdown")}
    body = c.post("/api/knowledge/ingest/preview", files=files).json()
    assert body["enabled"] is True and body["source_type"] == "markdown"
    assert body["source"] == "notes.md" and "some body text" in body["snippet"]
    assert ks.docs == []


def test_ingest_preview_url_no_persist(monkeypatch):
    import ingestion
    from ingestion import ExtractResult

    monkeypatch.setattr(
        ingestion,
        "extract_url",
        lambda u, **kw: ExtractResult(text="fetched article body" * 10, title="Article", source_type="html"),
    )
    ks = _IngestKS()
    c = _client(monkeypatch, knowledge=ks)
    body = c.post("/api/knowledge/ingest/preview", data={"url": "https://example.com/post"}).json()
    assert body["enabled"] is True and body["source_type"] == "html"
    assert body["source"] == "https://example.com/post" and body["title"] == "Article"
    assert ks.docs == []


def test_ingest_preview_counts_multiple_chunks(monkeypatch):
    """A long document previews the same multi-chunk count ingestion would produce
    (chunker defaults when the store double exposes no knobs)."""
    ks = _IngestKS()
    c = _client(monkeypatch, knowledge=ks)
    long_text = " ".join(f"word{i}" for i in range(1200))  # well over the 1200-char default
    body = c.post("/api/knowledge/ingest/preview", data={"text": long_text}).json()
    assert body["chunks"] > 1
    assert body["truncated"] is True and len(body["snippet"]) == 1500
    assert ks.docs == []


def test_ingest_preview_requires_a_source(monkeypatch):
    c = _client(monkeypatch, knowledge=_IngestKS())
    assert c.post("/api/knowledge/ingest/preview", data={}).status_code == 400


def test_ingest_preview_unsupported_type_returns_415(monkeypatch):
    c = _client(monkeypatch, knowledge=_IngestKS())
    files = {"file": ("blob.bin", b"\x00\x01\x02\x03", "application/octet-stream")}
    assert c.post("/api/knowledge/ingest/preview", files=files).status_code == 415


def test_ingest_preview_disabled_when_store_off(monkeypatch):
    c = _client(monkeypatch)  # no knowledge store
    assert c.post("/api/knowledge/ingest/preview", data={"text": "x"}).json() == {"enabled": False}


# ── chat attachments (/api/knowledge/attach) — tiered, session-scoped ─────────
import types as _types  # noqa: E402


def _attach_client(monkeypatch, ks, *, budget=20):
    import runtime.state as rs

    monkeypatch.setattr(
        rs.STATE,
        "graph_config",
        _types.SimpleNamespace(knowledge_attach_inline_budget=budget),
        raising=False,
    )
    return _client(monkeypatch, knowledge=ks)


def test_attach_small_doc_inlines(monkeypatch):
    ks = _IngestKS()
    c = _attach_client(monkeypatch, ks, budget=200)
    files = {"file": ("note.txt", b"a short attached note", "text/plain")}
    body = c.post("/api/knowledge/attach", data={"session_id": "s1"}, files=files).json()
    assert body["mode"] == "inline" and body["chunks"] == 0
    assert "a short attached note" in body["context"]
    assert ks.docs == []  # nothing indexed for a small doc


def test_attach_large_doc_indexes_session_scoped(monkeypatch):
    ks = _IngestKS()
    c = _attach_client(monkeypatch, ks, budget=20)
    big = b"word " * 50  # 250 chars > 20-char budget
    files = {"file": ("big.txt", big, "text/plain")}
    body = c.post("/api/knowledge/attach", data={"session_id": "s1"}, files=files).json()
    assert body["mode"] == "indexed" and body["chunks"] == 2
    assert "indexed for retrieval" in body["context"]  # lede + retrieval note, not a dump
    assert len(body["context"]) < 250  # only the lede inlined, not the whole doc
    content, kw = ks.docs[0]
    assert kw["domain"] == "attachment" and kw["namespace"] == "attach:s1"


def test_attach_requires_session_id(monkeypatch):
    c = _attach_client(monkeypatch, _IngestKS())
    files = {"file": ("note.txt", b"hi", "text/plain")}
    assert c.post("/api/knowledge/attach", files=files, data={"session_id": "  "}).status_code == 400


def test_attach_disabled_when_store_off(monkeypatch):
    c = _client(monkeypatch)
    files = {"file": ("note.txt", b"hi", "text/plain")}
    assert c.post("/api/knowledge/attach", data={"session_id": "s1"}, files=files).json() == {"enabled": False}


# ── Commons promote/forget (ADR 0041 / bd-2wu) ──────────────────────────────────


def _layered(tmp_path):
    from knowledge.layered import LayeredKnowledgeStore
    from knowledge.store import KnowledgeStore

    return LayeredKnowledgeStore(
        KnowledgeStore(str(tmp_path / "priv.db")), KnowledgeStore(str(tmp_path / "commons.db"))
    )


def test_knowledge_promote_then_forget(monkeypatch, tmp_path):
    """A private chunk promotes into the commons via the route; forget removes the
    commons copy by its commons-tier id. Search/list surface the tier tag."""
    store = _layered(tmp_path)
    cid = store._private.add_chunk("deploy runbook: drain, ship, verify", domain="reference")
    c = _client(monkeypatch, knowledge=store)

    assert c.post(f"/api/knowledge/{cid}/promote").json() == {"enabled": True, "promoted": True}
    # The browse view now shows a commons-tier row.
    rows = c.get("/api/knowledge/search?q=").json()["results"]
    commons = [r for r in rows if r.get("tier") == "commons"]
    assert commons and "deploy runbook" in commons[0]["content"]

    assert c.post(f"/api/knowledge/{commons[0]['id']}/forget").json() == {"enabled": True, "forgotten": True}
    rows = c.get("/api/knowledge/search?q=").json()["results"]
    assert not any(r.get("tier") == "commons" for r in rows)


def test_knowledge_promote_not_layered_hints(monkeypatch, tmp_path):
    """A plain (non-layered) store has no commons — the route hints, not errors."""
    from knowledge.store import KnowledgeStore

    c = _client(monkeypatch, knowledge=KnowledgeStore(str(tmp_path / "k.db")))
    r = c.post("/api/knowledge/1/promote").json()
    assert r["enabled"] is True and r["promoted"] is False and "layered" in r["error"]
    r = c.post("/api/knowledge/1/forget").json()
    assert r["forgotten"] is False and "layered" in r["error"]


# ── lifecycle-preserving edits + review filter (ADR 0108 D7, review round) ────


def test_chunk_update_keeps_lifecycle_and_confirms(monkeypatch, tmp_path):
    from knowledge.store import KnowledgeStore

    store = KnowledgeStore(tmp_path / "kb.db")
    cid = store.add_chunk(
        "agent guess",
        domain="notes",
        source_type="conversation",
        subject="ops",
        delivery_policy="on_demand",
        expires_at="2027-03-01T00:00:00+00:00",
        namespace="proj-x",
    )
    before = store.list_chunks(limit=1)[0]
    assert before.review_state == "pending"
    c = _client(monkeypatch, knowledge=store)
    r = c.put(f"/api/knowledge/chunks/{cid}", json={"content": "agent guess, corrected"})
    assert r.status_code == 200 and r.json()["replaced"] is True
    after = store.list_chunks(limit=1)[0]
    assert after.id != cid and after.content == "agent guess, corrected"
    assert after.domain == "notes"  # defaults to the row's own domain
    assert (after.subject, after.delivery_policy, after.expires_at, after.namespace) == (
        "ops",
        "on_demand",
        "2027-03-01T00:00:00+00:00",
        "proj-x",
    )
    assert after.memory_kind == before.memory_kind
    assert after.source_type == "operator" and after.review_state == "confirmed"  # an edit asserts the content


def test_chunk_update_keeps_a_rejected_row_rejected(monkeypatch, tmp_path):
    from knowledge.store import KnowledgeStore

    store = KnowledgeStore(tmp_path / "kb.db")
    cid = store.add_chunk("bad guess", domain="notes", source_type="conversation")
    assert store.set_review_state(cid, "rejected")
    c = _client(monkeypatch, knowledge=store)
    assert c.put(f"/api/knowledge/chunks/{cid}", json={"content": "bad guess, edited"}).status_code == 200
    assert store.list_chunks(limit=1)[0].review_state == "rejected"  # re-opening is the review route's job


def test_chunk_update_unknown_id_is_404(monkeypatch, tmp_path):
    from knowledge.store import KnowledgeStore

    c = _client(monkeypatch, knowledge=KnowledgeStore(tmp_path / "kb.db"))
    assert c.put("/api/knowledge/chunks/999", json={"content": "x"}).status_code == 404


def test_knowledge_search_review_state_filter(monkeypatch, tmp_path):
    from knowledge.store import KnowledgeStore

    store = KnowledgeStore(tmp_path / "kb.db")
    store.add_chunk("console truth", domain="general", source_type="operator")
    store.add_chunk("agent guess", domain="general", source_type="conversation")
    c = _client(monkeypatch, knowledge=store)
    listed = c.get("/api/knowledge/search?review_state=pending").json()["results"]
    assert [r["content"] for r in listed] == ["agent guess"]
    hits = c.get("/api/knowledge/search?q=truth&review_state=confirmed").json()["results"]
    assert [r["content"] for r in hits] == ["console truth"]
    assert c.get("/api/knowledge/search?q=truth&review_state=pending").json()["results"] == []
    assert c.get("/api/knowledge/search?review_state=maybe").status_code == 400
    assert len(c.get("/api/knowledge/search?review_state=").json()["results"]) == 2  # empty = unfiltered


def test_chunk_update_keeps_an_always_on_row_always_on(monkeypatch, tmp_path):
    """ADR 0108 D6 + D7 (B4): an always-on row on a NON-hot domain edited from the
    Knowledge view keeps ``delivery_policy="always"`` — it must not silently leave
    the always-on set — and still lists in the memory inspector's hot view (which
    selects by policy, exactly like the per-turn reader)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import runtime.state as rs
    from knowledge.store import KnowledgeStore
    from operator_api.memory_routes import register_memory_routes

    store = KnowledgeStore(tmp_path / "kb.db")
    cid = store.add_chunk(
        "operator prefers metric units",
        domain="preferences",
        delivery_policy="always",
        source_type="operator",
        subject="operator",
    )
    monkeypatch.setattr(rs.STATE, "knowledge_store", store, raising=False)
    monkeypatch.setattr(rs.STATE, "skills_index", None, raising=False)
    app = FastAPI()
    register_knowledge_routes(app)
    register_memory_routes(app)
    c = TestClient(app)

    body = c.put(f"/api/knowledge/chunks/{cid}", json={"content": "operator prefers imperial units"}).json()
    assert body["replaced"] is True
    new_id = body["id"]

    rows = store.list_chunks(delivery_policy="always")
    assert [r.id for r in rows] == [new_id]
    assert rows[0].domain == "preferences" and rows[0].delivery_policy == "always"
    assert rows[0].subject == "operator"  # lifecycle fields ride along (D7)

    hot = c.get("/api/memory/hot").json()
    assert [r["id"] for r in hot["chunks"]] == [new_id]
    assert hot["chunks"][0]["injecting"] is True  # in the per-turn window too
    assert [i for i, _ in store.get_hot_memory_entries()] == [new_id]
