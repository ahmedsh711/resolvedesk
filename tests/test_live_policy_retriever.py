"""Tests for synthetic policy seeding and DatabasePolicyRetriever routing."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from resolvedesk_api import app as api_app
from resolvedesk_api.app import ApiSettings, DatabasePolicyRetriever, _build_default_orchestrator
from resolvedesk_api.demo_model import DemoPolicyRetriever
from resolvedesk_api.server import create_app_from_env
from resolvedesk_bank import (
    SYNTHETIC_POLICY_DOCUMENTS,
    Base,
    Customer,
    PolicyChunk,
    PolicyDocument,
    create_session_factory,
    seed_synthetic_policies,
)
from resolvedesk_core.ports import PolicyPassage
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


def _make_sqlite_session_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


class _StubEmbedder:
    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5") -> None:
        self._model_name = model_name

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return 3

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]

    def embed_query(self, query: str) -> list[float]:
        _ = query
        return [0.1, 0.2, 0.3]


def _make_fake_pg_session_factory(
    *,
    has_docs: bool,
    has_embeddings: bool,
) -> tuple[sessionmaker[Session], MagicMock]:
    fake_session = MagicMock(spec=Session)
    fake_session.get_bind.return_value = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    doc_result = MagicMock()
    doc_result.first.return_value = ("pol_dispute_001",) if has_docs else None

    emb_result = MagicMock()
    emb_result.first.return_value = ("pol_dispute_001::c0",) if has_embeddings else None

    fake_session.execute.side_effect = [doc_result, emb_result] if has_docs else [doc_result]

    cm = MagicMock()
    cm.__enter__.return_value = fake_session
    cm.__exit__.return_value = False

    factory = MagicMock(spec=sessionmaker)
    factory.return_value = cm
    return factory, fake_session


def test_seed_synthetic_policies_inserts_six_docs_and_is_idempotent() -> None:
    expected_ids = {
        "pol_dispute_001",
        "pol_refund_001",
        "pol_card_001",
        "pol_transfer_001",
        "pol_verify_001",
        "pol_handover_001",
    }
    assert len(SYNTHETIC_POLICY_DOCUMENTS) == 6
    by_id = {doc.doc_id: doc for doc in SYNTHETIC_POLICY_DOCUMENTS}
    assert set(by_id) == expected_ids
    assert "$10,000.00" in by_id["pol_transfer_001"].content
    assert "disputes, fee refunds, or transfers over" in by_id["pol_handover_001"].content

    sf = _make_sqlite_session_factory()
    with sf() as session:
        first = seed_synthetic_policies(session)
        assert first.inserted == 6
        assert first.updated == 0
        assert first.skipped == 0
        assert first.deleted == 0
        assert first.chunks_written >= 6

        docs = session.scalars(select(PolicyDocument)).all()
        chunks = session.scalars(select(PolicyChunk)).all()
        assert {doc.doc_id for doc in docs} == expected_ids
        assert len(chunks) == first.chunks_written
        assert all(chunk.embedding is None for chunk in chunks)

        second = seed_synthetic_policies(session)
        assert second.inserted == 0
        assert second.updated == 0
        assert second.skipped == 6
        assert second.deleted == 0
        assert second.chunks_written == 0


def test_database_policy_retriever_uses_fallback_on_sqlite() -> None:
    sf = _make_sqlite_session_factory()
    with sf() as session:
        seed_synthetic_policies(session)

    retriever = DatabasePolicyRetriever(sf, fallback=DemoPolicyRetriever())
    results = retriever.search("fee refund limit", top_k=3)
    assert results
    assert results[0].chunk_id == "pol_fee_001"
    assert retriever.search("fee refund", top_k=0) == []

    no_fallback = DatabasePolicyRetriever(sf, fallback=None)
    assert no_fallback.search("fee refund", top_k=3) == []


def test_database_policy_retriever_postgres_empty_uses_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sf, fake_session = _make_fake_pg_session_factory(has_docs=False, has_embeddings=False)
    fallback_passage = PolicyPassage(
        chunk_id="fallback_1",
        doc_id="doc_fb",
        title="Fallback",
        text="Fallback policy text",
        score=0.5,
        version=1,
    )
    fallback = MagicMock()
    fallback.search.return_value = [fallback_passage]

    pg_cls = MagicMock()
    monkeypatch.setattr(api_app, "PostgresPolicyRetriever", pg_cls)

    retriever = DatabasePolicyRetriever(sf, fallback=fallback)
    results = retriever.search("dispute charge", top_k=4)

    assert results == [fallback_passage]
    fallback.search.assert_called_once_with("dispute charge", top_k=4)
    pg_cls.assert_not_called()
    assert fake_session.execute.call_count == 1


def test_database_policy_retriever_postgres_fts_only_uses_fts_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sf, fake_session = _make_fake_pg_session_factory(has_docs=True, has_embeddings=False)
    expected = [
        PolicyPassage(
            chunk_id="pol_refund_001::c0",
            doc_id="pol_refund_001",
            title="Fee Refund Policy",
            text="Automated fee refunds are capped at $100.00.",
            score=0.8,
            version=1,
        )
    ]

    captured: dict[str, Any] = {}

    class _FakePgRetriever:
        def __init__(self, session_factory: Any, **kwargs: Any) -> None:
            captured["session_factory"] = session_factory
            captured["kwargs"] = kwargs

        def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
            captured["query"] = query
            captured["top_k"] = top_k
            return expected

    embedder_cls = MagicMock()
    monkeypatch.setattr(api_app, "PostgresPolicyRetriever", _FakePgRetriever)
    monkeypatch.setattr(api_app, "FastEmbedTextEmbedder", embedder_cls)

    fallback = MagicMock()
    retriever = DatabasePolicyRetriever(sf, fallback=fallback)
    results = retriever.search("fee refund cap", top_k=5)

    assert results == expected
    assert captured["session_factory"] is sf
    assert captured["kwargs"] == {"mode": "fts"}
    assert captured["query"] == "fee refund cap"
    assert captured["top_k"] == 5
    embedder_cls.assert_not_called()
    fallback.search.assert_not_called()
    assert fake_session.execute.call_count == 2


def test_database_policy_retriever_postgres_embeddings_uses_hybrid_rrf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sf, fake_session = _make_fake_pg_session_factory(has_docs=True, has_embeddings=True)
    expected = [
        PolicyPassage(
            chunk_id="pol_card_001::c0",
            doc_id="pol_card_001",
            title="Card Freeze and Protection Policy",
            text="Freeze lost or stolen cards after confirmation.",
            score=0.92,
            version=1,
        )
    ]

    captured: dict[str, Any] = {}

    class _FakePgRetriever:
        def __init__(self, session_factory: Any, **kwargs: Any) -> None:
            captured["session_factory"] = session_factory
            captured["kwargs"] = kwargs

        def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
            captured["query"] = query
            captured["top_k"] = top_k
            return expected

    lazy_embedder = _StubEmbedder(model_name="BAAI/bge-small-en-v1.5")
    embedder_cls = MagicMock(return_value=lazy_embedder)
    monkeypatch.setattr(api_app, "PostgresPolicyRetriever", _FakePgRetriever)
    monkeypatch.setattr(api_app, "FastEmbedTextEmbedder", embedder_cls)

    retriever = DatabasePolicyRetriever(sf, fallback=DemoPolicyRetriever())
    results = retriever.search("lost card freeze", top_k=6)

    assert results == expected
    assert captured["session_factory"] is sf
    assert captured["kwargs"]["mode"] == "hybrid_rrf"
    assert captured["kwargs"]["embedder"] is lazy_embedder
    assert captured["query"] == "lost card freeze"
    assert captured["top_k"] == 6
    embedder_cls.assert_called_once_with(model_name="BAAI/bge-small-en-v1.5")
    assert fake_session.execute.call_count == 2

    # Second call on the same lazy retriever reuses the cached embedder.
    sf_repeat, _ = _make_fake_pg_session_factory(has_docs=True, has_embeddings=True)
    retriever._session_factory = sf_repeat
    repeat_results = retriever.search("stolen card", top_k=4)
    assert repeat_results == expected
    assert captured["kwargs"]["embedder"] is lazy_embedder
    embedder_cls.assert_called_once_with(model_name="BAAI/bge-small-en-v1.5")

    # Explicit embedder bypasses FastEmbedTextEmbedder entirely.
    sf2, _ = _make_fake_pg_session_factory(has_docs=True, has_embeddings=True)
    explicit_embedder = _StubEmbedder(model_name="custom/embed-model")
    embedder_cls.reset_mock()
    retriever2 = DatabasePolicyRetriever(
        sf2,
        fallback=DemoPolicyRetriever(),
        embedder=explicit_embedder,
        embedding_model="custom/embed-model",
    )
    retriever2.search("freeze card", top_k=3)
    assert captured["kwargs"]["embedder"] is explicit_embedder
    embedder_cls.assert_not_called()


def test_build_default_orchestrator_gemini_defaults_to_gemini_3_5_flash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    captured_config: dict[str, Any] = {}
    captured_retrievers: list[Any] = []

    class _FakeAdapter:
        def __init__(self, config: Any) -> None:
            captured_config["config"] = config

        def generate(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("generate should not be called")

    real_orchestrator = api_app.ProductionTurnOrchestrator

    def _capturing_orchestrator(*args: Any, **kwargs: Any) -> Any:
        captured_retrievers.append(kwargs.get("retriever"))
        return real_orchestrator(*args, **kwargs)

    monkeypatch.setattr(api_app, "OpenAIModelAdapter", _FakeAdapter)
    monkeypatch.setattr(api_app, "ProductionTurnOrchestrator", _capturing_orchestrator)

    settings = ApiSettings(database_url="sqlite:///:memory:", model_mode="gemini")
    sf = _make_sqlite_session_factory()

    _build_default_orchestrator(settings, session_factory=sf)
    assert captured_config["config"].model == "gemini-3.5-flash"
    assert isinstance(captured_retrievers[-1], DatabasePolicyRetriever)

    monkeypatch.setenv("GEMINI_MODEL", "")
    _build_default_orchestrator(settings, session_factory=sf)
    assert captured_config["config"].model == "gemini-3.5-flash"

    _build_default_orchestrator(settings)
    assert isinstance(captured_retrievers[-1], DemoPolicyRetriever)


def test_create_app_from_env_seeds_bank_and_policies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("RESOLVEDESK_LOCAL_AUTH", "1")
    monkeypatch.setenv("RESOLVEDESK_SEED_DEMO", "1")
    monkeypatch.setenv("RESOLVEDESK_MODEL_MODE", "demo")

    captured_engines: list[Any] = []
    real_create_sf = api_app.create_session_factory

    def _capturing_sf(engine: Any) -> sessionmaker[Session]:
        captured_engines.append(engine)
        return real_create_sf(engine)

    monkeypatch.setattr("resolvedesk_api.server.create_session_factory", _capturing_sf)

    app = create_app_from_env()
    assert app is not None
    assert len(captured_engines) == 1

    sf = real_create_sf(captured_engines[0])
    with sf() as session:
        customers = session.scalars(select(Customer)).all()
        docs = session.scalars(select(PolicyDocument)).all()
        chunks = session.scalars(select(PolicyChunk)).all()

    assert len(customers) == 5
    assert len(docs) == 6
    assert len(chunks) >= 6
