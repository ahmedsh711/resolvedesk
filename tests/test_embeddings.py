"""Offline unit tests for local fastembed embedder and reranker adapters."""

from collections.abc import Iterable, Sequence
from typing import Any

import pytest
from resolvedesk_bank.embeddings import FastEmbedReranker, FastEmbedTextEmbedder
from resolvedesk_core.ports import PassageReranker, PolicyPassage, TextEmbedder


class FakeEmbeddingBackend:
    """In-memory stand-in for fastembed.TextEmbedding."""

    def __init__(self, vectors_by_text: dict[str, list[float]] | None = None) -> None:
        self.calls: list[tuple[list[str], int]] = []
        self._vectors_by_text = vectors_by_text or {}

    def embed(
        self, documents: Sequence[str], batch_size: int = 256
    ) -> Iterable[Sequence[float]]:
        docs = list(documents)
        self.calls.append((docs, batch_size))
        for doc in docs:
            if doc in self._vectors_by_text:
                yield self._vectors_by_text[doc]
            else:
                yield [float(len(doc)), 1.0, 2.0, 3.0]


class FakeRerankerBackend:
    """In-memory stand-in for fastembed.rerank.cross_encoder.TextCrossEncoder."""

    def __init__(self, scores: Sequence[float]) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self._scores = list(scores)

    def rerank(self, query: str, documents: Sequence[str]) -> Iterable[float]:
        self.calls.append((query, list(documents)))
        return iter(self._scores)


def _passage(
    chunk_id: str,
    text: str,
    *,
    doc_id: str = "doc-1",
    title: str = "Card Policy",
    score: float = 0.25,
    version: int = 3,
) -> PolicyPassage:
    return PolicyPassage(
        chunk_id=chunk_id,
        doc_id=doc_id,
        title=title,
        text=text,
        score=score,
        version=version,
    )


def test_protocol_conformance() -> None:
    embedder: TextEmbedder = FastEmbedTextEmbedder(
        model_factory=lambda: FakeEmbeddingBackend()
    )
    reranker: PassageReranker = FastEmbedReranker(
        model_factory=lambda: FakeRerankerBackend([])
    )

    assert isinstance(embedder, TextEmbedder)
    assert isinstance(reranker, PassageReranker)
    assert embedder.model_name == "BAAI/bge-small-en-v1.5"
    assert reranker.model_name == "Xenova/ms-marco-MiniLM-L-6-v2"


def test_embedder_loads_model_lazily_and_caches_instance() -> None:
    factory_calls = 0
    backend = FakeEmbeddingBackend()

    def make_backend() -> FakeEmbeddingBackend:
        nonlocal factory_calls
        factory_calls += 1
        return backend

    embedder = FastEmbedTextEmbedder(batch_size=8, model_factory=make_backend)
    assert factory_calls == 0

    vec = embedder.embed_query("overdraft fee")
    assert factory_calls == 1
    assert isinstance(vec, list)
    assert all(isinstance(v, float) for v in vec)

    docs = embedder.embed_documents(["first", "second"])
    assert factory_calls == 1
    assert len(docs) == 2
    assert backend.calls[-1] == (["first", "second"], 8)


def test_embed_documents_empty_skips_backend() -> None:
    factory_calls = 0

    def make_backend() -> FakeEmbeddingBackend:
        nonlocal factory_calls
        factory_calls += 1
        return FakeEmbeddingBackend()

    embedder = FastEmbedTextEmbedder(model_factory=make_backend)

    assert embedder.embed_documents([]) == []
    assert factory_calls == 0


def test_e5_prefixes_applied_without_double_prefixing() -> None:
    backend = FakeEmbeddingBackend()
    embedder = FastEmbedTextEmbedder(
        model_name="intfloat/multilingual-e5-small",
        batch_size=16,
        model_factory=lambda: backend,
    )

    embedder.embed_documents(["hello world", "passage: already prefixed"])
    embedder.embed_query("fee schedule")
    embedder.embed_query("query: already prefixed")

    assert backend.calls == [
        (["passage: hello world", "passage: already prefixed"], 16),
        (["query: fee schedule"], 16),
        (["query: already prefixed"], 16),
    ]


def test_non_e5_model_leaves_text_unchanged() -> None:
    backend = FakeEmbeddingBackend()
    embedder = FastEmbedTextEmbedder(
        model_name="BAAI/bge-small-en-v1.5",
        batch_size=4,
        model_factory=lambda: backend,
    )

    embedder.embed_documents(["plain text", "passage: kept as-is"])
    embedder.embed_query("search term")

    assert backend.calls == [
        (["plain text", "passage: kept as-is"], 4),
        (["search term"], 4),
    ]


def test_dimensions_inferred_cached_and_validated() -> None:
    backend = FakeEmbeddingBackend(
        {
            "dimension check": [0.1, 0.2, 0.3],
            "valid": [1.0, 2.0, 3.0],
            "bad": [1.0, 2.0],
        }
    )
    embedder = FastEmbedTextEmbedder(model_factory=lambda: backend)

    assert embedder.dimensions == 3
    assert embedder.dimensions == 3
    assert len(backend.calls) == 1

    assert embedder.embed_documents(["valid"]) == [[1.0, 2.0, 3.0]]
    with pytest.raises(ValueError, match="dimension"):
        embedder.embed_documents(["bad"])


def test_explicit_dimensions_detects_mismatch() -> None:
    backend = FakeEmbeddingBackend({"hello": [1.0, 2.0, 3.0]})
    embedder = FastEmbedTextEmbedder(dimensions=4, model_factory=lambda: backend)

    assert embedder.dimensions == 4
    assert backend.calls == []

    with pytest.raises(ValueError, match="dimension"):
        embedder.embed_query("hello")


def test_inconsistent_document_dimensions_raise_value_error() -> None:
    backend = FakeEmbeddingBackend(
        {
            "a": [1.0, 2.0],
            "b": [1.0, 2.0, 3.0],
        }
    )
    embedder = FastEmbedTextEmbedder(model_factory=lambda: backend)

    with pytest.raises(ValueError, match="dimension"):
        embedder.embed_documents(["a", "b"])


def test_embed_converts_non_list_vectors_to_python_floats() -> None:
    class FakeArrayVector:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def __iter__(self) -> Any:
            return iter(self._items)

    class ArrayBackend:
        def embed(
            self, documents: Sequence[str], batch_size: int = 256
        ) -> Iterable[Iterable[Any]]:
            return (FakeArrayVector([1, 2.5, 3]) for _ in documents)

    embedder = FastEmbedTextEmbedder(model_factory=ArrayBackend)
    result = embedder.embed_documents(["doc"])

    assert result == [[1.0, 2.5, 3.0]]
    assert all(type(value) is float for value in result[0])


def test_reranker_loads_model_lazily_and_caches_instance() -> None:
    factory_calls = 0
    backend = FakeRerankerBackend([0.4, 0.9])

    def make_backend() -> FakeRerankerBackend:
        nonlocal factory_calls
        factory_calls += 1
        return backend

    reranker = FastEmbedReranker(model_factory=make_backend)
    assert factory_calls == 0

    passages = [_passage("c-1", "first"), _passage("c-2", "second")]
    reranker.rerank("query", passages, top_k=2)
    reranker.rerank("query", passages, top_k=1)

    assert factory_calls == 1


def test_reranker_sorts_scores_preserves_fields_and_breaks_ties_deterministically() -> None:
    backend = FakeRerankerBackend([0.7, 0.9, 0.7, 0.2])
    reranker = FastEmbedReranker(model_factory=lambda: backend)
    passages = [
        _passage("chunk-b", "text b", doc_id="d2", title="Title B", score=0.1, version=4),
        _passage("chunk-z", "text z", doc_id="d1", title="Title Z", score=0.2, version=2),
        _passage("chunk-a", "text a", doc_id="d3", title="Title A", score=0.3, version=5),
        _passage("chunk-c", "text c", doc_id="d4", title="Title C", score=0.4, version=1),
    ]

    ranked = reranker.rerank("overdraft", passages, top_k=3)

    assert backend.calls == [("overdraft", ["text b", "text z", "text a", "text c"])]
    assert [p.chunk_id for p in ranked] == ["chunk-z", "chunk-a", "chunk-b"]
    assert [p.score for p in ranked] == [0.9, 0.7, 0.7]
    assert all(type(p.score) is float for p in ranked)

    assert ranked[0].doc_id == "d1"
    assert ranked[0].title == "Title Z"
    assert ranked[0].text == "text z"
    assert ranked[0].version == 2
    assert passages[0].score == 0.1


def test_reranker_handles_empty_passages_and_top_k_bounds() -> None:
    factory_calls = 0

    def make_backend() -> FakeRerankerBackend:
        nonlocal factory_calls
        factory_calls += 1
        return FakeRerankerBackend([])

    reranker = FastEmbedReranker(model_factory=make_backend)
    passages = [_passage("c-1", "text")]

    assert reranker.rerank("q", [], top_k=5) == []
    assert reranker.rerank("q", passages, top_k=0) == []
    assert factory_calls == 0

    with pytest.raises(ValueError, match="top_k"):
        reranker.rerank("q", passages, top_k=-1)


def test_reranker_raises_on_score_count_mismatch() -> None:
    backend = FakeRerankerBackend([0.5])
    reranker = FastEmbedReranker(model_factory=lambda: backend)
    passages = [_passage("c-1", "one"), _passage("c-2", "two")]

    with pytest.raises(RuntimeError, match="score"):
        reranker.rerank("q", passages, top_k=2)
