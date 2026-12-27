"""Local ONNX embedding and reranking adapters backed by fastembed."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from typing import Any, Protocol

from resolvedesk_core.ports import PolicyPassage

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_RERANKER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"

_E5_QUERY_PREFIX = "query: "
_E5_PASSAGE_PREFIX = "passage: "


class _EmbeddingBackend(Protocol):
    """Minimal protocol satisfied by fastembed.TextEmbedding."""

    def embed(
        self, documents: Sequence[str], batch_size: int = 256
    ) -> Iterable[Iterable[Any]]: ...


class _RerankerBackend(Protocol):
    """Minimal protocol satisfied by fastembed.rerank.cross_encoder.TextCrossEncoder."""

    def rerank(self, query: str, documents: Sequence[str]) -> Iterable[float]: ...


def _apply_prefix(text: str, prefix: str, *, is_e5: bool) -> str:
    if not is_e5 or text.startswith(prefix):
        return text
    return f"{prefix}{text}"


class FastEmbedTextEmbedder:
    """Lazy-loading local ONNX text embedder conforming to TextEmbedder."""

    def __init__(
        self,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        *,
        batch_size: int = 32,
        cache_dir: str | None = None,
        model_factory: Callable[[], _EmbeddingBackend] | None = None,
        dimensions: int | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be positive, got {batch_size}")
        if dimensions is not None and dimensions < 1:
            raise ValueError(f"dimensions must be positive, got {dimensions}")

        self._model_name = model_name
        self._batch_size = batch_size
        self._cache_dir = cache_dir
        self._dimensions = dimensions
        self._is_e5 = "e5" in model_name.lower()
        self._model_factory = model_factory if model_factory is not None else self._default_factory
        self._backend: _EmbeddingBackend | None = None

    def _default_factory(self) -> _EmbeddingBackend:
        from fastembed import TextEmbedding

        return TextEmbedding(model_name=self._model_name, cache_dir=self._cache_dir)

    def _get_backend(self) -> _EmbeddingBackend:
        if self._backend is None:
            self._backend = self._model_factory()
        return self._backend

    @property
    def model_name(self) -> str:
        """Return the configured embedding model name."""
        return self._model_name

    @property
    def dimensions(self) -> int:
        """Return embedding vector width, inferring and caching it on first access."""
        if self._dimensions is None:
            self._dimensions = len(self.embed_query("dimension check"))
        return self._dimensions

    def _embed_prepared(self, prepared: Sequence[str]) -> list[list[float]]:
        backend = self._get_backend()
        raw_vectors = list(backend.embed(prepared, batch_size=self._batch_size))
        if len(raw_vectors) != len(prepared):
            raise RuntimeError(
                f"Expected {len(prepared)} embeddings from {self._model_name}, "
                f"got {len(raw_vectors)}"
            )

        vectors = [[float(value) for value in raw] for raw in raw_vectors]
        for vector in vectors:
            if not vector:
                raise ValueError(f"Empty embedding vector returned by {self._model_name}")
            if self._dimensions is None:
                self._dimensions = len(vector)
            elif len(vector) != self._dimensions:
                raise ValueError(
                    f"Embedding dimension mismatch for {self._model_name}: "
                    f"expected {self._dimensions}, got {len(vector)}"
                )
        return vectors

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed a batch of document texts into uniform-length float vectors."""
        if not texts:
            return []
        prepared = [_apply_prefix(text, _E5_PASSAGE_PREFIX, is_e5=self._is_e5) for text in texts]
        return self._embed_prepared(prepared)

    def embed_query(self, query: str) -> list[float]:
        """Embed a single search query into a float vector."""
        prepared = _apply_prefix(query, _E5_QUERY_PREFIX, is_e5=self._is_e5)
        return self._embed_prepared([prepared])[0]


class FastEmbedReranker:
    """Lazy-loading local ONNX cross-encoder reranker conforming to PassageReranker."""

    def __init__(
        self,
        model_name: str = DEFAULT_RERANKER_MODEL,
        *,
        cache_dir: str | None = None,
        model_factory: Callable[[], _RerankerBackend] | None = None,
    ) -> None:
        self._model_name = model_name
        self._cache_dir = cache_dir
        self._model_factory = model_factory if model_factory is not None else self._default_factory
        self._backend: _RerankerBackend | None = None

    def _default_factory(self) -> _RerankerBackend:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        return TextCrossEncoder(model_name=self._model_name, cache_dir=self._cache_dir)

    def _get_backend(self) -> _RerankerBackend:
        if self._backend is None:
            self._backend = self._model_factory()
        return self._backend

    @property
    def model_name(self) -> str:
        """Return the configured reranker model name."""
        return self._model_name

    def rerank(
        self, query: str, passages: Sequence[PolicyPassage], *, top_k: int
    ) -> list[PolicyPassage]:
        """Score and sort passages by descending relevance with deterministic tie-breaking."""
        if top_k < 0:
            raise ValueError(f"top_k must be non-negative, got {top_k}")
        if top_k == 0 or not passages:
            return []

        backend = self._get_backend()
        docs = [passage.text for passage in passages]
        scores = list(backend.rerank(query, docs))
        if len(scores) != len(passages):
            raise RuntimeError(
                f"Expected {len(passages)} reranker scores from {self._model_name}, "
                f"got {len(scores)}"
            )

        scored = [
            replace(passage, score=float(score))
            for passage, score in zip(passages, scores, strict=True)
        ]
        scored.sort(key=lambda passage: (-passage.score, passage.chunk_id))
        return scored[:top_k]
