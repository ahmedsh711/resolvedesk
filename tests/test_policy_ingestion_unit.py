"""Unit tests for idempotent policy document ingestion on SQLite."""

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from resolvedesk_bank.models import Base
from resolvedesk_bank.policy_ingestion import (
    IngestionStats,
    PolicyDocumentInput,
    chunk_policy_text,
    compute_content_hash,
    ingest_policy_documents,
    load_tau2_policy_documents,
)
from resolvedesk_bank.policy_models import PolicyChunk, PolicyDocument
from sqlalchemy import Engine, create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker


class FakeEmbedder:
    """Deterministic fake embedder that records every batch call."""

    def __init__(self, model_name: str = "fake-embed-v1", *, dimensions: int = 3) -> None:
        self._model_name = model_name
        self._dimensions = dimensions
        self.calls: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        batch = list(texts)
        self.calls.append(batch)
        return [[float(i + 1), float(len(text)), 0.5] for i, text in enumerate(batch)]

    def embed_query(self, query: str) -> list[float]:
        return [float(len(query))] + [0.0] * (self._dimensions - 1)


class BadCountEmbedder(FakeEmbedder):
    """Fake embedder that returns fewer vectors than requested."""

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return []


def _make_engine(*, enable_fk: bool = True) -> Engine:
    engine = create_engine("sqlite:///:memory:")
    if enable_fk:

        @event.listens_for(engine, "connect")
        def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


@pytest.fixture
def session_factory() -> Iterator[sessionmaker[Session]]:
    engine = _make_engine(enable_fk=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def test_chunk_policy_text_whole_doc_and_empty_content() -> None:
    assert chunk_policy_text("  Fee Policy  ", "  No fee applies.  ", strategy="whole_doc") == [
        "Fee Policy\n\nNo fee applies."
    ]
    assert chunk_policy_text("  Empty Notice  ", "   \n\t  ", strategy="whole_doc") == [
        "Empty Notice"
    ]
    assert chunk_policy_text("Empty Notice", "", strategy="split") == ["Empty Notice"]


def test_chunk_policy_text_split_paragraphs_with_prefix_and_overlap() -> None:
    p1 = _words("a", 8)
    p2 = _words("b", 8)
    p3 = _words("c", 8)
    content = f"{p1}\n\n{p2}\n\n{p3}"

    chunks = chunk_policy_text(
        "Card Policy",
        content,
        strategy="split",
        max_words=18,
        overlap_words=4,
    )

    assert len(chunks) == 2
    for chunk in chunks:
        assert chunk.startswith("Card Policy\n\n")
        body = chunk.removeprefix("Card Policy\n\n")
        assert len(body.split()) <= 18

    first_body_words = chunks[0].removeprefix("Card Policy\n\n").split()
    second_body_words = chunks[1].removeprefix("Card Policy\n\n").split()
    assert second_body_words[:4] == first_body_words[-4:]
    assert all(word in second_body_words for word in p3.split())


def test_chunk_policy_text_split_single_long_paragraph_and_zero_overlap() -> None:
    content = _words("w", 25)
    chunks = chunk_policy_text(
        "Long Doc",
        content,
        strategy="split",
        max_words=10,
        overlap_words=3,
    )

    assert len(chunks) == 4
    for chunk in chunks:
        assert chunk.startswith("Long Doc\n\n")
        assert len(chunk.removeprefix("Long Doc\n\n").split()) <= 10

    for prev, curr in pairwise(chunks):
        prev_words = prev.removeprefix("Long Doc\n\n").split()
        curr_words = curr.removeprefix("Long Doc\n\n").split()
        assert curr_words[:3] == prev_words[-3:]

    no_overlap = chunk_policy_text(
        "Long Doc",
        content,
        strategy="split",
        max_words=10,
        overlap_words=0,
    )
    assert [c.removeprefix("Long Doc\n\n") for c in no_overlap] == [
        _words("w", 10),
        " ".join(f"w{i}" for i in range(10, 20)),
        " ".join(f"w{i}" for i in range(20, 25)),
    ]


def test_chunk_policy_text_split_fits_and_tail_overflow_boundary() -> None:
    short = _words("s", 10)
    assert chunk_policy_text("Title", short, strategy="split", max_words=10, overlap_words=2) == [
        f"Title\n\n{short}"
    ]

    # First paragraph (8 words) + second paragraph (9 words) exceeds max_words=10 when overlap=3.
    p1 = _words("p", 8)
    p2 = _words("q", 9)
    chunks = chunk_policy_text(
        "Boundary",
        f"{p1}\n\n{p2}",
        strategy="split",
        max_words=10,
        overlap_words=3,
    )
    assert len(chunks) >= 2
    for chunk in chunks:
        assert chunk.startswith("Boundary\n\n")
        assert len(chunk.removeprefix("Boundary\n\n").split()) <= 10
    for prev, curr in pairwise(chunks):
        prev_words = prev.removeprefix("Boundary\n\n").split()
        curr_words = curr.removeprefix("Boundary\n\n").split()
        assert curr_words[:3] == prev_words[-3:]


@pytest.mark.parametrize(
    ("strategy", "max_words", "overlap_words"),
    [
        ("whole_doc", 0, 0),
        ("whole_doc", -5, 0),
        ("split", 10, -1),
        ("split", 10, 10),
        ("split", 10, 12),
        ("split", True, 0),
        ("split", 10, False),
        ("unknown", 10, 2),
    ],
)
def test_chunk_policy_text_invalid_params_raise(
    strategy: str, max_words: int, overlap_words: int
) -> None:
    with pytest.raises(ValueError):
        chunk_policy_text(
            "Title",
            "Some content",
            strategy=strategy,  # type: ignore[arg-type]
            max_words=max_words,
            overlap_words=overlap_words,
        )


def test_compute_content_hash_sensitivity() -> None:
    base = compute_content_hash(
        "Title",
        "Body",
        chunk_strategy="whole_doc",
        embedding_model="model-a",
        max_words=220,
        overlap_words=40,
    )
    assert (
        compute_content_hash(
            "Title 2",
            "Body",
            chunk_strategy="whole_doc",
            embedding_model="model-a",
        )
        != base
    )
    assert (
        compute_content_hash(
            "Title",
            "Body 2",
            chunk_strategy="whole_doc",
            embedding_model="model-a",
        )
        != base
    )
    assert (
        compute_content_hash(
            "Title",
            "Body",
            chunk_strategy="split",
            embedding_model="model-a",
        )
        != base
    )
    assert (
        compute_content_hash(
            "Title",
            "Body",
            chunk_strategy="whole_doc",
            embedding_model="model-b",
        )
        != base
    )
    assert (
        compute_content_hash(
            "Title",
            "Body",
            chunk_strategy="whole_doc",
            embedding_model="model-a",
            max_words=100,
            overlap_words=10,
        )
        == base
    )

    split_base = compute_content_hash(
        "Title",
        "Body",
        chunk_strategy="split",
        embedding_model="model-a",
        max_words=220,
        overlap_words=40,
    )
    assert (
        compute_content_hash(
            "Title",
            "Body",
            chunk_strategy="split",
            embedding_model="model-a",
            max_words=120,
            overlap_words=40,
        )
        != split_base
    )
    assert (
        compute_content_hash(
            "Title",
            "Body",
            chunk_strategy="split",
            embedding_model="model-a",
            max_words=220,
            overlap_words=20,
        )
        != split_base
    )


def test_load_tau2_policy_documents(tmp_path: Path) -> None:
    (tmp_path / "b.json").write_text(
        json.dumps({"id": "doc_b", "title": "B", "content": "Beta"}),
        encoding="utf-8",
    )
    (tmp_path / "a.json").write_text(
        json.dumps({"id": "doc_a", "title": "A", "content": "Alpha"}),
        encoding="utf-8",
    )
    (tmp_path / "ignore.txt").write_text("not json", encoding="utf-8")

    docs = load_tau2_policy_documents(tmp_path)
    assert docs == [
        PolicyDocumentInput(doc_id="doc_a", title="A", content="Alpha"),
        PolicyDocumentInput(doc_id="doc_b", title="B", content="Beta"),
    ]

    with pytest.raises(FileNotFoundError):
        load_tau2_policy_documents(tmp_path / "missing")

    with pytest.raises(NotADirectoryError):
        load_tau2_policy_documents(tmp_path / "a.json")


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        json.dumps({"title": "A", "content": "Alpha"}),
        json.dumps({"id": "   ", "title": "A", "content": "Alpha"}),
        json.dumps({"id": "doc_a", "title": 123, "content": "Alpha"}),
        json.dumps({"id": "doc_a", "title": "A"}),
    ],
)
def test_load_tau2_policy_documents_rejects_bad_json_fields(
    tmp_path: Path, payload: str
) -> None:
    (tmp_path / "bad.json").write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        load_tau2_policy_documents(tmp_path)


def test_ingest_insert_skip_update_and_shrink_chunks(
    session_factory: sessionmaker[Session],
) -> None:
    valid_from = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    long_body = _words("tok", 25)
    initial_docs = [
        PolicyDocumentInput(
            doc_id="doc_1",
            title="Doc One",
            content=long_body,
            valid_from=valid_from,
        ),
        PolicyDocumentInput(doc_id="doc_2", title="Doc Two", content="Short policy text."),
    ]
    embedder = FakeEmbedder("embed-v1")

    with session_factory() as session:
        stats1 = ingest_policy_documents(
            session,
            initial_docs,
            embedder=embedder,
            chunk_strategy="split",
            max_words=10,
            overlap_words=2,
        )

    assert stats1 == IngestionStats(inserted=2, updated=0, skipped=0, deleted=0, chunks_written=4)
    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 4

    with session_factory() as session:
        doc1_v1 = session.get_one(PolicyDocument, "doc_1")
        doc2_v1 = session.get_one(PolicyDocument, "doc_2")
        assert doc1_v1.version == 1
        assert doc2_v1.version == 1
        doc1_hash_v1 = doc1_v1.content_hash
        doc1_updated_v1 = doc1_v1.updated_at
        doc1_valid_from_v1 = doc1_v1.valid_from
        doc2_updated_v1 = doc2_v1.updated_at
        doc1_chunks_v1 = list(
            session.scalars(
                select(PolicyChunk)
                .where(PolicyChunk.doc_id == "doc_1")
                .order_by(PolicyChunk.chunk_index)
            ).all()
        )
        assert [c.id for c in doc1_chunks_v1] == ["doc_1::c0", "doc_1::c1", "doc_1::c2"]
        assert all(
            c.embedding_model == "embed-v1" and c.embedding is not None for c in doc1_chunks_v1
        )
        assert all(c.search_vector == c.text for c in doc1_chunks_v1)

    # Second run on unchanged docs: zero writes, zero embedder calls, timestamps/versions intact.
    embedder.calls.clear()
    with session_factory() as session:
        stats2 = ingest_policy_documents(
            session,
            initial_docs,
            embedder=embedder,
            chunk_strategy="split",
            max_words=10,
            overlap_words=2,
        )

    assert stats2 == IngestionStats(inserted=0, updated=0, skipped=2, deleted=0, chunks_written=0)
    assert embedder.calls == []

    with session_factory() as session:
        doc1_after = session.get_one(PolicyDocument, "doc_1")
        doc2_after = session.get_one(PolicyDocument, "doc_2")
        assert doc1_after.version == 1
        assert doc1_after.updated_at == doc1_updated_v1
        assert doc2_after.version == 1
        assert doc2_after.updated_at == doc2_updated_v1

    # Update doc_1 so it shrinks from 3 chunks down to 1 chunk; doc_2 must stay untouched.
    updated_docs = [
        PolicyDocumentInput(doc_id="doc_1", title="Doc One", content="Now concise."),
        initial_docs[1],
    ]
    with session_factory() as session:
        stats3 = ingest_policy_documents(
            session,
            updated_docs,
            embedder=embedder,
            chunk_strategy="split",
            max_words=10,
            overlap_words=2,
        )

    assert stats3 == IngestionStats(inserted=0, updated=1, skipped=1, deleted=0, chunks_written=1)
    assert embedder.calls == [["Doc One\n\nNow concise."]]

    with session_factory() as session:
        doc1_v2 = session.get_one(PolicyDocument, "doc_1")
        doc2_v2 = session.get_one(PolicyDocument, "doc_2")
        assert doc1_v2.version == 2
        assert doc1_v2.content_hash != doc1_hash_v1
        assert doc1_v2.valid_from == doc1_valid_from_v1
        assert doc2_v2.version == 1
        assert doc2_v2.updated_at == doc2_updated_v1

        doc1_chunks_v2 = list(
            session.scalars(select(PolicyChunk).where(PolicyChunk.doc_id == "doc_1")).all()
        )
        assert [c.id for c in doc1_chunks_v2] == ["doc_1::c0"]
        assert doc1_chunks_v2[0].version == 2
        assert doc1_chunks_v2[0].text == "Doc One\n\nNow concise."


def test_ingest_reembeds_when_embedding_model_changes(
    session_factory: sessionmaker[Session],
) -> None:
    docs = [PolicyDocumentInput(doc_id="doc_1", title="Doc One", content="Body text.")]
    embedder_v1 = FakeEmbedder("model-v1")
    embedder_v2 = FakeEmbedder("model-v2")

    with session_factory() as session:
        assert ingest_policy_documents(session, docs, embedder=embedder_v1).inserted == 1

    with session_factory() as session:
        stats = ingest_policy_documents(session, docs, embedder=embedder_v2)

    assert stats == IngestionStats(inserted=0, updated=1, skipped=0, deleted=0, chunks_written=1)
    assert len(embedder_v2.calls) == 1

    with session_factory() as session:
        doc = session.get_one(PolicyDocument, "doc_1")
        chunk = session.get_one(PolicyChunk, "doc_1::c0")
        assert doc.version == 2
        assert chunk.version == 2
        assert chunk.embedding_model == "model-v2"


def test_ingest_delete_missing_cleans_chunks_even_without_sqlite_fk() -> None:
    engine = _make_engine(enable_fk=False)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        docs = [
            PolicyDocumentInput(doc_id="keep", title="Keep", content="Stay."),
            PolicyDocumentInput(doc_id="drop", title="Drop", content="Remove."),
        ]
        with factory() as session:
            assert ingest_policy_documents(session, docs).inserted == 2

        with factory() as session:
            stats_keep = ingest_policy_documents(session, docs[:1], delete_missing=False)
        assert stats_keep == IngestionStats(
            inserted=0, updated=0, skipped=1, deleted=0, chunks_written=0
        )

        with factory() as session:
            stats_delete = ingest_policy_documents(session, docs[:1], delete_missing=True)
        assert stats_delete == IngestionStats(
            inserted=0, updated=0, skipped=1, deleted=1, chunks_written=0
        )

        with factory() as session:
            assert session.get(PolicyDocument, "drop") is None
            assert session.get(PolicyChunk, "drop::c0") is None
            assert session.get(PolicyDocument, "keep") is not None
            chunk = session.get_one(PolicyChunk, "keep::c0")
            assert chunk.embedding is None
            assert chunk.embedding_model is None
    finally:
        engine.dispose()


def test_ingest_rejects_duplicates_and_bad_embedder_count(
    session_factory: sessionmaker[Session],
) -> None:
    embedder = FakeEmbedder()
    dup_docs = [
        PolicyDocumentInput(doc_id="dup", title="One", content="A"),
        PolicyDocumentInput(doc_id="dup", title="Two", content="B"),
    ]
    with session_factory() as session:
        with pytest.raises(ValueError, match="Duplicate doc_id"):
            ingest_policy_documents(session, dup_docs, embedder=embedder)
    assert embedder.calls == []

    bad_embedder = BadCountEmbedder()
    with session_factory() as session:
        with pytest.raises(ValueError, match="mismatched vector count"):
            ingest_policy_documents(
                session,
                [PolicyDocumentInput(doc_id="doc_1", title="One", content="A")],
                embedder=bad_embedder,
            )

    with session_factory() as session:
        assert session.scalars(select(PolicyDocument)).all() == []
        assert session.scalars(select(PolicyChunk)).all() == []


def test_ingest_inside_caller_transaction_uses_savepoint(
    session_factory: sessionmaker[Session],
) -> None:
    docs = [PolicyDocumentInput(doc_id="doc_tx", title="TX", content="Body")]
    with session_factory() as session:
        with session.begin():
            stats = ingest_policy_documents(session, docs)
            assert stats.inserted == 1
            assert session.in_transaction() is True

    with session_factory() as session:
        assert session.get(PolicyDocument, "doc_tx") is not None
