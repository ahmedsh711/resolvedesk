"""Pure-stdlib port definitions for policy retrieval and model inference."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable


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


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """Token counts and estimated USD cost for a single model call."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class ModelMessage:
    """A single message sent to a language model."""

    role: Literal["system", "user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class ModelResponse:
    """Normalized output returned by a model provider."""

    content: str
    usage: ModelUsage
    model: str
    latency_ms: float


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Declarative metadata describing a tool exposed to the agent."""

    name: str
    description: str
    parameters_schema: dict[str, Any]
    is_write: bool = False


@runtime_checkable
class ModelPort(Protocol):
    """Port for generating structured or text completions from an LLM."""

    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse: ...
