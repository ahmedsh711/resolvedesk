"""Pure-stdlib port definitions for policy retrieval."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class PolicyPassage:
    """A single retrieved policy chunk with its relevance score."""

    chunk_id: str
    doc_id: str
    title: str
    text: str
    score: float
    version: int


@runtime_checkable
class PolicyRetriever(Protocol):
    """Port for searching policy passages."""

    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]: ...


@runtime_checkable
class TextEmbedder(Protocol):
    """Port for embedding documents and queries into dense vectors."""

    @property
    def model_name(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...


@runtime_checkable
class PassageReranker(Protocol):
    """Port for reranking candidate policy passages."""

    @property
    def model_name(self) -> str: ...

    def rerank(
        self, query: str, passages: Sequence[PolicyPassage], *, top_k: int
    ) -> list[PolicyPassage]: ...
