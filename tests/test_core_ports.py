import ast
import sys
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
from resolvedesk_core import (
    ModelMessage,
    ModelPort,
    ModelResponse,
    ModelUsage,
    PassageReranker,
    PolicyPassage,
    PolicyRetriever,
    TextEmbedder,
    ToolSpec,
)

CORE_SRC = Path(__file__).resolve().parent.parent / "packages" / "core" / "src" / "resolvedesk_core"
FORBIDDEN_INFRA = {
    "fastapi",
    "boto3",
    "sqlalchemy",
    "langfuse",
    "psycopg",
    "openai",
    "fastembed",
    "pgvector",
    "httpx",
}


def _make_passage(chunk_id: str = "doc-1:0", score: float = 0.85) -> PolicyPassage:
    return PolicyPassage(
        chunk_id=chunk_id,
        doc_id="doc-1",
        title="Overdraft Fees",
        text="Standard overdraft fees apply once per day.",
        score=score,
        version=2,
    )


class FakeRetriever:
    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
        return [_make_passage(chunk_id=f"q:{query}:0")][:top_k]


class FakeEmbedder:
    @property
    def model_name(self) -> str:
        return "fake-embed-v1"

    @property
    def dimensions(self) -> int:
        return 3

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [[float(len(t)), 0.0, 1.0] for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return [float(len(query)), 1.0, 0.0]


class FakeReranker:
    @property
    def model_name(self) -> str:
        return "fake-rerank-v1"

    def rerank(
        self, query: str, passages: Sequence[PolicyPassage], *, top_k: int
    ) -> list[PolicyPassage]:
        return list(passages)[:top_k]


class FakeModel:
    def generate(
        self,
        messages: Sequence[ModelMessage],
        *,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> ModelResponse:
        return ModelResponse(
            content=f"echo:{len(messages)}:{response_schema is not None}:{temperature}:{timeout_s}",
            usage=ModelUsage(prompt_tokens=10, completion_tokens=5, cost_usd=0.001),
            model="fake-model-v1",
            latency_ms=12.5,
        )


class IncompleteObject:
    pass


def test_policy_passage_fields_and_equality() -> None:
    p1 = _make_passage()
    p2 = _make_passage()
    p3 = _make_passage(score=0.5)

    assert p1.chunk_id == "doc-1:0"
    assert p1.doc_id == "doc-1"
    assert p1.title == "Overdraft Fees"
    assert p1.text == "Standard overdraft fees apply once per day."
    assert p1.score == 0.85
    assert p1.version == 2

    assert p1 == p2
    assert p1 != p3
    assert hash(p1) == hash(p2)


def test_policy_passage_is_frozen_and_slotted() -> None:
    passage = _make_passage()

    with pytest.raises(FrozenInstanceError):
        passage.score = 0.1  # type: ignore[misc]

    assert not hasattr(passage, "__dict__")


def test_protocol_structural_conformance() -> None:
    retriever = FakeRetriever()
    embedder = FakeEmbedder()
    reranker = FakeReranker()
    model = FakeModel()
    incomplete = IncompleteObject()

    assert isinstance(retriever, PolicyRetriever)
    assert isinstance(embedder, TextEmbedder)
    assert isinstance(reranker, PassageReranker)
    assert isinstance(model, ModelPort)

    assert not isinstance(incomplete, PolicyRetriever)
    assert not isinstance(incomplete, TextEmbedder)
    assert not isinstance(incomplete, PassageReranker)
    assert not isinstance(incomplete, ModelPort)

    results = retriever.search("overdraft", top_k=1)
    assert len(results) == 1
    assert isinstance(results[0], PolicyPassage)

    assert embedder.model_name == "fake-embed-v1"
    assert embedder.dimensions == 3
    assert embedder.embed_documents(["a", "bb"]) == [[1.0, 0.0, 1.0], [2.0, 0.0, 1.0]]
    assert embedder.embed_query("abc") == [3.0, 1.0, 0.0]

    assert reranker.model_name == "fake-rerank-v1"
    assert reranker.rerank("overdraft", results, top_k=1) == results

    messages = [
        ModelMessage(role="system", content="You are helpful."),
        ModelMessage(role="user", content="Hello"),
    ]
    response = model.generate(messages, response_schema={"type": "object"}, temperature=0.2)
    assert response.model == "fake-model-v1"
    assert response.content == "echo:2:True:0.2:30.0"
    assert response.usage == ModelUsage(prompt_tokens=10, completion_tokens=5, cost_usd=0.001)
    assert response.latency_ms == 12.5


def test_model_and_tool_dataclasses_are_frozen_and_slotted() -> None:
    usage = ModelUsage()
    assert usage == ModelUsage(prompt_tokens=0, completion_tokens=0, cost_usd=0.0)
    message = ModelMessage(role="user", content="Check balance")
    response = ModelResponse(content="ok", usage=usage, model="m1", latency_ms=4.0)
    spec = ToolSpec(
        name="get_balance",
        description="Return current account balance.",
        parameters_schema={"type": "object", "properties": {}},
    )
    assert spec.is_write is False

    for obj, field, value in [
        (usage, "prompt_tokens", 1),
        (message, "content", "other"),
        (response, "content", "other"),
        (spec, "is_write", True),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field, value)
        assert not hasattr(obj, "__dict__")


def _assert_allowed_import(module_name: str, path: Path, allowed: frozenset[str]) -> None:
    top_level = module_name.split(".", 1)[0]
    assert top_level not in FORBIDDEN_INFRA, f"Forbidden import {top_level!r} in {path}"
    assert top_level in allowed, f"Disallowed import {top_level!r} in {path}"


def test_ports_module_uses_only_stdlib_imports() -> None:
    ports_path = CORE_SRC / "ports.py"
    allowed = frozenset(sys.stdlib_module_names)
    tree = ast.parse(ports_path.read_text(encoding="utf-8"), filename=str(ports_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _assert_allowed_import(alias.name, ports_path, allowed)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Unexpected relative import in {ports_path}"
            if node.module is None:
                continue
            _assert_allowed_import(node.module, ports_path, allowed)


def test_core_package_respects_import_allowlist() -> None:
    py_files = sorted(CORE_SRC.rglob("*.py"))
    assert py_files, f"No Python files found under {CORE_SRC}"
    allowed = frozenset(sys.stdlib_module_names | {"resolvedesk_core", "pydantic", "langgraph"})

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    _assert_allowed_import(alias.name, path, allowed)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0 or node.module is None:
                    continue
                _assert_allowed_import(node.module, path, allowed)
