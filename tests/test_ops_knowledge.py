"""ops.knowledge (ADR 0075 D2) — the shared ingest op both the agent tool and the console
route now call. Extraction (the ingestion engine) is covered by test_ingestion.py; these
test the op itself: source dispatch, result shape, typed error kinds, the dry-run preview,
and the op-registry metadata that seeds the safe-operator profile + operations catalog."""

from __future__ import annotations

import ingestion
import pytest
from ingestion import ExtractResult, MissingDependency, UnsupportedSource

from ops import OpContext, registry
from ops.knowledge import MIN_URL_INGEST_CHARS, IngestError, IngestSource, ingest, ingest_preview


class _FakeStore:
    def __init__(self):
        self.docs: list[tuple[str, dict]] = []
        self._chunk_max_chars = 1000
        self._chunk_overlap_chars = 100
        self._chunk_min_chars = 100

    def add_document(self, content, **kw):
        self.docs.append((content, kw))
        return [1, 2, 3]


def _ctx(store=None):
    return OpContext(knowledge_store=store if store is not None else _FakeStore(), graph_config=None)


async def test_ingest_url_stores_and_returns_result(monkeypatch):
    monkeypatch.setattr(
        ingestion, "extract_url", lambda url, **kw: ExtractResult(text="x" * MIN_URL_INGEST_CHARS, title="T", source_type="html")
    )
    store = _FakeStore()
    res = await ingest(IngestSource.from_url("https://x/post"), domain="research", ctx=_ctx(store))
    assert res.ids == [1, 2, 3] and res.chunks == 3 and res.chars == MIN_URL_INGEST_CHARS
    assert res.title == "T" and res.source_type == "html" and res.source == "https://x/post"
    content, kw = store.docs[0]
    assert content == "x" * MIN_URL_INGEST_CHARS and kw["domain"] == "research" and kw["source"] == "https://x/post"


async def test_ingest_title_override_wins_over_extracted():
    res = await ingest(IngestSource.from_text("hello world", title="Extracted"), title="Override", ctx=_ctx())
    assert res.title == "Override" and res.source == "console" and res.source_type == "text"


async def test_ingest_upload_dispatches_to_extract_bytes(monkeypatch):
    seen: dict = {}

    def _xb(name, data, ctype, **kw):
        seen.update(name=name, data=data, ctype=ctype, has_describe="describe" in kw)
        return ExtractResult(text="pdf text", title=None, source_type="pdf")

    monkeypatch.setattr(ingestion, "extract_bytes", _xb)
    res = await ingest(IngestSource.from_upload(b"%PDF-1.7", "doc.pdf", "application/pdf"), ctx=_ctx())
    assert seen["name"] == "doc.pdf" and seen["data"] == b"%PDF-1.7" and seen["ctype"] == "application/pdf"
    assert res.source == "doc.pdf" and res.source_type == "pdf" and res.title is None


async def test_audio_ingest_survives_unbuildable_inherited_image_model(monkeypatch):
    from graph.config import LangGraphConfig

    monkeypatch.setattr("graph.llm.create_transcribe_fn", lambda config: lambda *args: "spoken words")

    def unavailable(config, model_name):
        raise ValueError("main model connection unavailable")

    monkeypatch.setattr("graph.model_roles.create_llm", unavailable)
    ctx = OpContext(knowledge_store=_FakeStore(), graph_config=LangGraphConfig(model_name="main"))
    result = await ingest(
        IngestSource.from_upload(b"audio", "clip.mp3", "audio/mpeg"), ctx=ctx,
    )
    assert result.chars == len("spoken words")
    assert ctx.knowledge_store.docs[0][0] == "spoken words"


async def test_ingest_missing_file_is_not_found():
    with pytest.raises(IngestError) as ei:
        await ingest(IngestSource.from_path("/no/such/file-xyz.txt"), ctx=_ctx())
    assert ei.value.kind == "not_found"


async def test_ingest_no_source_raises():
    with pytest.raises(IngestError) as ei:
        await ingest(IngestSource(), ctx=_ctx())
    assert ei.value.kind == "no_source"


async def test_ingest_empty_when_nothing_lands(monkeypatch):
    monkeypatch.setattr(
        ingestion, "extract_url", lambda url, **kw: ExtractResult(text="x" * MIN_URL_INGEST_CHARS, title=None, source_type="html")
    )
    store = _FakeStore()
    store.add_document = lambda content, **kw: []  # store rejected / produced no chunks
    with pytest.raises(IngestError) as ei:
        await ingest(IngestSource.from_url("https://x"), ctx=_ctx(store))
    assert ei.value.kind == "empty"


async def test_extract_error_kinds_map(monkeypatch):
    def _missing(url, **kw):
        raise MissingDependency("need yt-dlp")

    monkeypatch.setattr(ingestion, "extract_url", _missing)
    with pytest.raises(IngestError) as ei:
        await ingest(IngestSource.from_url("https://y"), ctx=_ctx())
    assert ei.value.kind == "missing_dependency" and "yt-dlp" in str(ei.value)

    def _unsupported(url, **kw):
        raise UnsupportedSource(".xyz")

    monkeypatch.setattr(ingestion, "extract_url", _unsupported)
    with pytest.raises(IngestError) as ei:
        await ingest(IngestSource.from_url("https://z"), ctx=_ctx())
    assert ei.value.kind == "unsupported"


async def test_preview_counts_without_storing(monkeypatch):
    monkeypatch.setattr(
        ingestion, "extract_url", lambda url, **kw: ExtractResult(text="x" * 2500, title="Big", source_type="html")
    )
    store = _FakeStore()
    prev = await ingest_preview(IngestSource.from_url("https://x"), ctx=_ctx(store), snippet_chars=100)
    assert store.docs == []  # nothing persisted — dry run
    assert prev.chunks >= 1 and prev.chars == 2500 and prev.truncated is True and len(prev.snippet) == 100
    assert prev.title == "Big" and prev.source == "https://x"


def test_registry_seeds_read_write_metadata():
    reg = registry()
    assert reg["knowledge.ingest"].mutates is True
    assert reg["knowledge.ingest_preview"].mutates is False  # dry run — admissible to read-only
    assert reg["knowledge.ingest"].summary  # non-empty one-liner for the catalog


@pytest.mark.parametrize("text", ["abcdef", "  abcdef  ", "", " " * 100, "x" * (MIN_URL_INGEST_CHARS - 1)])
async def test_short_url_rejected_before_store(monkeypatch, text):
    from unittest.mock import Mock

    async def extract(source, ctx):
        return ExtractResult(text=text, title=None, source_type="html"), source.url

    monkeypatch.setattr("ops.knowledge._extract", extract)
    write = Mock()
    monkeypatch.setattr("knowledge.add_document", write)
    store = _FakeStore()
    with pytest.raises(IngestError, match=str(len(text.strip()))) as exc:
        await ingest(IngestSource.from_url("https://example.com"), ctx=_ctx(store))
    assert exc.value.kind == "too_little_text"
    assert "empty or blocked" in str(exc.value)
    write.assert_not_called()
    assert store.docs == []


@pytest.mark.parametrize("kind", ["text", "path"])
async def test_short_non_url_still_ingests(tmp_path, kind):
    path = tmp_path / "note.txt"
    path.write_text("abcdef")
    source = IngestSource.from_path(str(path)) if kind == "path" else IngestSource.from_text("abcdef")
    store = _FakeStore()
    result = await ingest(source, ctx=_ctx(store))
    assert result.chars == 6
    assert store.docs[0][0] == "abcdef"
