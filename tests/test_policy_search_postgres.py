"""Integration tests for policy search schema, ingestion, and Postgres retrieval."""

import math
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from resolvedesk_bank import (
    PolicyChunk,
    PolicyDocument,
    PolicyDocumentInput,
    PostgresPolicyRetriever,
    create_bank_engine,
    create_session_factory,
    ingest_policy_documents,
)
from resolvedesk_core.ports import PolicyPassage
from sqlalchemy import Engine, select, text
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer

_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "packages" / "bank" / "alembic.ini"


def _normalize(values: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0.0:
        return [1.0] + [0.0] * (len(values) - 1)
    return [v / norm for v in values]


class _AxisFakeEmbedder:
    """Deterministic local TextEmbedder mapping keywords to normalized fixed-dim vectors."""

    def __init__(
        self,
        *,
        model_name: str = "fake-axis-4",
        dimensions: int = 4,
        axes: Sequence[tuple[str, ...]] = (
            ("wire", "transfer", "swift"),
            ("card", "debit", "frozen", "replacement"),
            ("overdraft", "savings", "checking"),
            ("mortgage", "escrow", "loan"),
        ),
        overrides: dict[str, list[float]] | None = None,
    ) -> None:
        self._model_name = model_name
        self._dimensions = dimensions
        self._axes = axes
        self._overrides = overrides or {}
        self.calls = 0
        self.batches: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _encode(self, content: str) -> list[float]:
        lower = content.lower()
        for marker, vector in self._overrides.items():
            if marker.lower() in lower:
                if len(vector) != self._dimensions:
                    raise ValueError(
                        f"Override vector length {len(vector)} != {self._dimensions}"
                    )
                return _normalize(vector)

        vec = [0.0] * self._dimensions
        for idx, keywords in enumerate(self._axes):
            if idx >= self._dimensions:
                break
            hits = sum(1 for kw in keywords if kw in lower)
            vec[idx] = float(hits)
        if all(v == 0.0 for v in vec):
            vec[self._dimensions - 1] = 1.0
        return _normalize(vec)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        batch = list(texts)
        self.batches.append(batch)
        return [self._encode(text) for text in batch]

    def embed_query(self, query: str) -> list[float]:
        return self._encode(query)


def _alembic_config(postgres_url: str) -> Config:
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", postgres_url.replace("%", "%%"))
    return cfg


def _existing_public_tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public'"
            )
        ).scalars()
        return set(rows)


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:1.0.0-pg17") as container:
        raw_url = container.get_connection_url()
        psycopg_url = (
            make_url(raw_url)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )
        command.upgrade(_alembic_config(psycopg_url), "head")
        yield psycopg_url


@pytest.fixture()
def pg_engine(postgres_url: str) -> Iterator[Engine]:
    engine = create_bank_engine(postgres_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE TABLE policy_chunks, policy_documents"))
        yield engine
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_policy_schema_migration_round_trip(postgres_url: str) -> None:
    cfg = _alembic_config(postgres_url)
    command.upgrade(cfg, "head")

    engine = create_bank_engine(postgres_url)
    try:
        tables_after_upgrade = _existing_public_tables(engine)
        assert {"policy_documents", "policy_chunks"}.issubset(tables_after_upgrade)

        try:
            command.downgrade(cfg, "0001")
            tables_after_downgrade = _existing_public_tables(engine)
            assert "policy_documents" not in tables_after_downgrade
            assert "policy_chunks" not in tables_after_downgrade
        finally:
            command.upgrade(cfg, "head")

        tables_after_reupgrade = _existing_public_tables(engine)
        assert {"policy_documents", "policy_chunks"}.issubset(tables_after_reupgrade)

        with engine.connect() as conn:
            ext_version = conn.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            ).scalar_one()
            assert isinstance(ext_version, str) and ext_version.strip() != ""

            index_def = conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' "
                    "AND tablename = 'policy_chunks' "
                    "AND indexname = 'ix_policy_chunks_search_vector'"
                )
            ).scalar_one()
            assert "using gin" in index_def.lower()
            assert "search_vector" in index_def.lower()
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_idempotent_ingestion_and_single_doc_update(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)
    embedder = _AxisFakeEmbedder()
    docs = [
        PolicyDocumentInput(
            doc_id="doc_wire",
            title="Wire Transfer Fees",
            content="Domestic wire transfer fee is 25 dollars.",
        ),
        PolicyDocumentInput(
            doc_id="doc_card",
            title="Debit Card Replacement",
            content="Frozen or lost debit card replacement is free.",
        ),
        PolicyDocumentInput(
            doc_id="doc_overdraft",
            title="Overdraft Protection",
            content="Transfers funds automatically from linked savings to checking.",
        ),
        PolicyDocumentInput(
            doc_id="doc_mortgage",
            title="Mortgage Escrow",
            content="Annual escrow analysis reviews property tax and insurance.",
        ),
    ]

    with factory() as session:
        first_stats = ingest_policy_documents(session, docs, embedder=embedder)
    assert (
        first_stats.inserted,
        first_stats.updated,
        first_stats.skipped,
        first_stats.deleted,
        first_stats.chunks_written,
    ) == (4, 0, 0, 0, 4)
    assert embedder.calls == 1
    assert len(embedder.batches[0]) == 4

    with factory() as session:
        initial_rows = {
            row.doc_id: (row.version, row.content_hash, row.updated_at)
            for row in session.scalars(select(PolicyDocument)).all()
        }
    assert all(version == 1 for version, _, _ in initial_rows.values())

    # Second run with identical inputs must skip everything and skip embedding calls.
    with factory() as session:
        second_stats = ingest_policy_documents(session, docs, embedder=embedder)
    assert (
        second_stats.inserted,
        second_stats.updated,
        second_stats.skipped,
        second_stats.deleted,
        second_stats.chunks_written,
    ) == (0, 0, 4, 0, 0)
    assert embedder.calls == 1

    with factory() as session:
        after_skip_rows = {
            row.doc_id: (row.version, row.content_hash, row.updated_at)
            for row in session.scalars(select(PolicyDocument)).all()
        }
    assert after_skip_rows == initial_rows

    # Modify exactly one document: only that doc should be re-embedded and bumped to v2.
    modified_docs = [
        PolicyDocumentInput(
            doc_id="doc_wire",
            title="Wire Transfer Fees",
            content="Domestic wire transfer fee is 30 dollars and international is 50 dollars.",
        ),
        *docs[1:],
    ]
    with factory() as session:
        update_stats = ingest_policy_documents(session, modified_docs, embedder=embedder)
    assert (
        update_stats.inserted,
        update_stats.updated,
        update_stats.skipped,
        update_stats.deleted,
        update_stats.chunks_written,
    ) == (0, 1, 3, 0, 1)
    assert embedder.calls == 2
    assert len(embedder.batches[1]) == 1
    assert "30 dollars" in embedder.batches[1][0]

    with factory() as session:
        after_update_rows = {
            row.doc_id: (row.version, row.content_hash, row.updated_at)
            for row in session.scalars(select(PolicyDocument)).all()
        }
        wire_chunk = session.get(PolicyChunk, "doc_wire::c0")
    assert wire_chunk is not None
    assert wire_chunk.version == 2
    assert after_update_rows["doc_wire"][0] == 2
    assert after_update_rows["doc_wire"][1] != initial_rows["doc_wire"][1]
    for untouched_id in ("doc_card", "doc_overdraft", "doc_mortgage"):
        assert after_update_rows[untouched_id] == initial_rows[untouched_id]


@pytest.mark.postgres
def test_fts_vector_hybrid_rrf_and_bm25_error(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)

    # Craft vectors so hybrid RRF ranks doc_both above docs strong on only one leg:
    # For query "dispute provisional credit" (override [1, 0, 0, 0]):
    #   doc_both:     FTS rank 2, vector rank 2 -> 1/62 + 1/62 = 0.032258...
    #   doc_fts_only: FTS rank 1, vector rank 4 -> 1/61 + 1/64 = 0.032018...
    #   doc_vec_only: FTS absent, vector rank 1 -> 0    + 1/61 = 0.016393...
    #   doc_noise:    FTS absent, vector rank 3 -> 0    + 1/63 = 0.015873...
    embedder = _AxisFakeEmbedder(
        model_name="rrf-fake-4",
        dimensions=4,
        overrides={
            "qrymarker": [1.0, 0.0, 0.0, 0.0],
            "vecmarker": [1.0, 0.0, 0.0, 0.0],
            "bothmarker": [0.95, 0.31, 0.0, 0.0],
            "noisemarker": [0.6, 0.8, 0.0, 0.0],
            "ftsmarker": [0.0, 1.0, 0.0, 0.0],
            "wiremarker": [0.0, 0.0, 1.0, 0.0],
        },
    )
    docs = [
        PolicyDocumentInput(
            doc_id="doc_fts_only",
            title="Dispute Provisional Credit",
            content=(
                "ftsmarker Dispute provisional credit rules apply to every provisional credit "
                "dispute. Provisional credit timelines explain dispute provisional credit steps."
            ),
        ),
        PolicyDocumentInput(
            doc_id="doc_both",
            title="Billing Dispute Handbook",
            content="bothmarker A customer may file a dispute for unauthorized charges.",
        ),
        PolicyDocumentInput(
            doc_id="doc_vec_only",
            title="Cardholder Protection Guide",
            content="vecmarker Temporary funds are reviewed by the claims team.",
        ),
        PolicyDocumentInput(
            doc_id="doc_noise",
            title="Branch Hours Notice",
            content="noisemarker Lobby service hours are nine to five on weekdays.",
        ),
        PolicyDocumentInput(
            doc_id="doc_wire",
            title="International Wire Transfer",
            content=(
                "wiremarker Outgoing SWIFT wire transfer settlement requires IBAN verification."
            ),
        ),
    ]

    with factory() as session:
        ingest_policy_documents(session, docs, embedder=embedder)

    # FTS handles a long, stopword-heavy natural-language customer question.
    fts_retriever = PostgresPolicyRetriever(factory, mode="fts")
    fts_hits = fts_retriever.search(
        "Hello, I would really like to know how I can get my international wire transfer "
        "through SWIFT settled if I am asked about IBAN verification, please?",
        top_k=5,
    )
    assert fts_hits
    assert all(isinstance(hit, PolicyPassage) for hit in fts_hits)
    assert fts_hits[0].doc_id == "doc_wire"

    # Vector search ranks the semantically aligned doc #1 via exact cosine distance.
    vector_retriever = PostgresPolicyRetriever(factory, mode="vector", embedder=embedder)
    vec_hits = vector_retriever.search("qrymarker", top_k=5)
    assert [hit.doc_id for hit in vec_hits[:4]] == [
        "doc_vec_only",
        "doc_both",
        "doc_noise",
        "doc_fts_only",
    ]
    assert vec_hits[0].score == pytest.approx(1.0)
    assert vec_hits[3].score == pytest.approx(0.0)

    # Verify the two-leg RRF ranking and exact 1/(60+rank) scores.
    fts_probe = fts_retriever.search("dispute provisional credit", top_k=5)
    assert [hit.doc_id for hit in fts_probe] == ["doc_fts_only", "doc_both"]

    hybrid_retriever = PostgresPolicyRetriever(
        factory, mode="hybrid_rrf", embedder=embedder, rrf_k=60
    )
    hybrid_hits = hybrid_retriever.search("qrymarker dispute provisional credit", top_k=5)
    assert [hit.doc_id for hit in hybrid_hits[:4]] == [
        "doc_both",
        "doc_fts_only",
        "doc_vec_only",
        "doc_noise",
    ]
    assert hybrid_hits[0].score == pytest.approx(1.0 / 62.0 + 1.0 / 62.0)
    assert hybrid_hits[1].score == pytest.approx(1.0 / 61.0 + 1.0 / 64.0)
    assert hybrid_hits[2].score == pytest.approx(1.0 / 61.0)
    assert hybrid_hits[3].score == pytest.approx(1.0 / 63.0)

    # bm25 fails cleanly when pg_textsearch is absent.
    bm25_retriever = PostgresPolicyRetriever(factory, mode="bm25")
    with pytest.raises(RuntimeError, match="pg_textsearch"):
        bm25_retriever.search("wire transfer", top_k=5)


@pytest.mark.postgres
def test_mixed_embedding_model_dimensions_are_strictly_isolated(pg_engine: Engine) -> None:
    factory = create_session_factory(pg_engine)
    embedder_a = _AxisFakeEmbedder(
        model_name="model-a",
        dimensions=4,
        overrides={
            "QUERY_SHARED": [1.0, 0.0, 0.0, 0.0],
            "MODEL_A_1": [1.0, 0.0, 0.0, 0.0],
            "MODEL_A_2": [0.7, 0.7, 0.0, 0.0],
        },
    )
    embedder_b = _AxisFakeEmbedder(
        model_name="model-b",
        dimensions=8,
        overrides={
            "QUERY_SHARED": [0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
            "MODEL_B_1": [0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
            "MODEL_B_2": [0.0, 0.0, 0.0, 0.0, 0.8, 0.6, 0.0, 0.0],
        },
    )

    docs_a = [
        PolicyDocumentInput(
            doc_id="doc_a1",
            title="Alpha Card Fee",
            content="MODEL_A_1 Shared refund policy details for alpha accounts.",
        ),
        PolicyDocumentInput(
            doc_id="doc_a2",
            title="Alpha Wire Limit",
            content="MODEL_A_2 Shared transfer limit rules for alpha accounts.",
        ),
    ]
    docs_b = [
        PolicyDocumentInput(
            doc_id="doc_b1",
            title="Beta Card Fee",
            content="MODEL_B_1 Shared refund policy details for beta accounts.",
        ),
        PolicyDocumentInput(
            doc_id="doc_b2",
            title="Beta Wire Limit",
            content="MODEL_B_2 Shared transfer limit rules for beta accounts.",
        ),
    ]

    with factory() as session:
        ingest_policy_documents(session, docs_a, embedder=embedder_a)
        ingest_policy_documents(session, docs_b, embedder=embedder_b)

    for mode in ("vector", "hybrid_rrf"):
        retriever_a = PostgresPolicyRetriever(factory, mode=mode, embedder=embedder_a)
        hits_a = retriever_a.search("QUERY_SHARED shared refund policy", top_k=10)
        assert {h.doc_id for h in hits_a} == {"doc_a1", "doc_a2"}
        assert hits_a[0].doc_id == "doc_a1"

        retriever_b = PostgresPolicyRetriever(factory, mode=mode, embedder=embedder_b)
        hits_b = retriever_b.search("QUERY_SHARED shared refund policy", top_k=10)
        assert {h.doc_id for h in hits_b} == {"doc_b1", "doc_b2"}
        assert hits_b[0].doc_id == "doc_b1"
