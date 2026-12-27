"""PostgreSQL policy retriever supporting FTS, vector, BM25, and hybrid RRF search."""

import math
import re
from collections.abc import Sequence
from typing import Literal, cast

from resolvedesk_core.ports import PassageReranker, PolicyPassage, TextEmbedder
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

SearchMode = Literal["fts", "vector", "hybrid_rrf", "bm25", "hybrid_bm25_rrf"]

_VALID_MODES: frozenset[str] = frozenset(
    {"fts", "vector", "hybrid_rrf", "bm25", "hybrid_bm25_rrf"}
)
_VECTOR_MODES: frozenset[str] = frozenset({"vector", "hybrid_rrf", "hybrid_bm25_rrf"})
_ALLOWED_BM25_COLUMNS: frozenset[str] = frozenset({"text"})
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "you",
        "your",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "not",
        "but",
        "from",
        "about",
        "into",
        "will",
        "would",
        "can",
        "could",
        "should",
        "what",
        "when",
        "where",
        "who",
        "how",
        "why",
        "their",
        "there",
        "they",
        "them",
        "been",
        "being",
        "just",
        "also",
        "very",
        "any",
        "all",
        "some",
        "one",
        "our",
        "out",
        "off",
        "get",
        "got",
        "did",
        "does",
        "may",
        "might",
        "want",
        "need",
        "please",
        "hello",
        "hi",
        "an",
        "as",
        "at",
        "be",
        "by",
        "do",
        "if",
        "in",
        "is",
        "it",
        "me",
        "my",
        "no",
        "of",
        "on",
        "or",
        "so",
        "to",
        "us",
        "we",
    }
)

_FTS_SQL = text(
    """
    WITH q AS (
        SELECT to_tsquery('english', :tsquery_expr) AS tsq
    )
    SELECT c.id AS chunk_id,
           c.doc_id,
           d.title,
           c.text,
           c.version,
           ts_rank_cd(c.search_vector, q.tsq, 32) AS score
    FROM policy_chunks AS c
    JOIN policy_documents AS d ON d.doc_id = c.doc_id
    CROSS JOIN q
    WHERE c.search_vector @@ q.tsq
    ORDER BY score DESC, c.id ASC
    LIMIT :fetch_limit
    """
)

# Isolate embedding_model inside a MATERIALIZED CTE before the vector operator
# so mixed-dimension embeddings from different models never crash or leak.
_VECTOR_SQL = text(
    """
    WITH filtered_chunks AS MATERIALIZED (
        SELECT c.id AS chunk_id, c.doc_id, c.text, c.version, c.embedding
        FROM policy_chunks AS c
        WHERE c.embedding_model = :embedding_model
          AND c.embedding IS NOT NULL
    )
    SELECT f.chunk_id,
           f.doc_id,
           d.title,
           f.text,
           f.version,
           1.0 - (f.embedding <=> CAST(:query_embedding AS vector)) AS score
    FROM filtered_chunks AS f
    JOIN policy_documents AS d ON d.doc_id = f.doc_id
    ORDER BY score DESC, f.chunk_id ASC
    LIMIT :fetch_limit
    """
)

_HYBRID_RRF_SQL = text(
    """
    WITH q AS (
        SELECT to_tsquery('english', :tsquery_expr) AS tsq
    ),
    fts_top AS (
        SELECT c.id AS chunk_id,
               ts_rank_cd(c.search_vector, q.tsq, 32) AS fts_score
        FROM policy_chunks AS c
        CROSS JOIN q
        WHERE c.search_vector @@ q.tsq
          AND c.embedding_model = :embedding_model
        ORDER BY fts_score DESC, c.id ASC
        LIMIT :candidate_limit
    ),
    fts_ranked AS (
        SELECT chunk_id,
               ROW_NUMBER() OVER (ORDER BY fts_score DESC, chunk_id ASC) AS rank
        FROM fts_top
    ),
    vec_filtered AS MATERIALIZED (
        SELECT c.id AS chunk_id, c.embedding
        FROM policy_chunks AS c
        WHERE c.embedding_model = :embedding_model
          AND c.embedding IS NOT NULL
    ),
    vec_top AS (
        SELECT v.chunk_id,
               (v.embedding <=> CAST(:query_embedding AS vector)) AS distance
        FROM vec_filtered AS v
        ORDER BY distance ASC, v.chunk_id ASC
        LIMIT :candidate_limit
    ),
    vec_ranked AS (
        SELECT chunk_id,
               ROW_NUMBER() OVER (ORDER BY distance ASC, chunk_id ASC) AS rank
        FROM vec_top
    ),
    rrf AS (
        SELECT COALESCE(f.chunk_id, v.chunk_id) AS chunk_id,
               COALESCE(1.0 / (:rrf_k + f.rank), 0.0)
               + COALESCE(1.0 / (:rrf_k + v.rank), 0.0) AS score
        FROM fts_ranked AS f
        FULL OUTER JOIN vec_ranked AS v ON f.chunk_id = v.chunk_id
    )
    SELECT c.id AS chunk_id,
           c.doc_id,
           d.title,
           c.text,
           c.version,
           r.score
    FROM rrf AS r
    JOIN policy_chunks AS c ON c.id = r.chunk_id
    JOIN policy_documents AS d ON d.doc_id = c.doc_id
    ORDER BY r.score DESC, c.id ASC
    LIMIT :fetch_limit
    """
)

_CHECK_PG_TEXTSEARCH_SQL = text(
    "SELECT 1 FROM pg_extension WHERE extname = 'pg_textsearch'"
)

_BM25_SQL = text(
    """
    SELECT c.id AS chunk_id,
           c.doc_id,
           d.title,
           c.text,
           c.version,
           -(c.text <@> to_bm25query(CAST(:bm25_query AS text))) AS score
    FROM policy_chunks AS c
    JOIN policy_documents AS d ON d.doc_id = c.doc_id
    ORDER BY (c.text <@> to_bm25query(CAST(:bm25_query AS text))) ASC, c.id ASC
    LIMIT :fetch_limit
    """
)

_BM25_WITH_INDEX_SQL = text(
    """
    SELECT c.id AS chunk_id,
           c.doc_id,
           d.title,
           c.text,
           c.version,
           -(c.text <@> to_bm25query(CAST(:bm25_query AS text), CAST(:bm25_index AS text))) AS score
    FROM policy_chunks AS c
    JOIN policy_documents AS d ON d.doc_id = c.doc_id
    ORDER BY (c.text <@> to_bm25query(CAST(:bm25_query AS text), CAST(:bm25_index AS text))) ASC,
             c.id ASC
    LIMIT :fetch_limit
    """
)

_HYBRID_BM25_RRF_SQL = text(
    """
    WITH bm25_top AS (
        SELECT c.id AS chunk_id,
               (c.text <@> to_bm25query(CAST(:bm25_query AS text))) AS bm25_raw
        FROM policy_chunks AS c
        WHERE c.embedding_model = :embedding_model
        ORDER BY bm25_raw ASC, c.id ASC
        LIMIT :candidate_limit
    ),
    bm25_ranked AS (
        SELECT chunk_id,
               ROW_NUMBER() OVER (ORDER BY bm25_raw ASC, chunk_id ASC) AS rank
        FROM bm25_top
    ),
    vec_filtered AS MATERIALIZED (
        SELECT c.id AS chunk_id, c.embedding
        FROM policy_chunks AS c
        WHERE c.embedding_model = :embedding_model
          AND c.embedding IS NOT NULL
    ),
    vec_top AS (
        SELECT v.chunk_id,
               (v.embedding <=> CAST(:query_embedding AS vector)) AS distance
        FROM vec_filtered AS v
        ORDER BY distance ASC, v.chunk_id ASC
        LIMIT :candidate_limit
    ),
    vec_ranked AS (
        SELECT chunk_id,
               ROW_NUMBER() OVER (ORDER BY distance ASC, chunk_id ASC) AS rank
        FROM vec_top
    ),
    rrf AS (
        SELECT COALESCE(b.chunk_id, v.chunk_id) AS chunk_id,
               COALESCE(1.0 / (:rrf_k + b.rank), 0.0)
               + COALESCE(1.0 / (:rrf_k + v.rank), 0.0) AS score
        FROM bm25_ranked AS b
        FULL OUTER JOIN vec_ranked AS v ON b.chunk_id = v.chunk_id
    )
    SELECT c.id AS chunk_id,
           c.doc_id,
           d.title,
           c.text,
           c.version,
           r.score
    FROM rrf AS r
    JOIN policy_chunks AS c ON c.id = r.chunk_id
    JOIN policy_documents AS d ON d.doc_id = c.doc_id
    ORDER BY r.score DESC, c.id ASC
    LIMIT :fetch_limit
    """
)

_HYBRID_BM25_WITH_INDEX_RRF_SQL = text(
    """
    WITH bm25_top AS (
        SELECT c.id AS chunk_id,
               (c.text <@> to_bm25query(CAST(:bm25_query AS text), CAST(:bm25_index AS text)))
                   AS bm25_raw
        FROM policy_chunks AS c
        WHERE c.embedding_model = :embedding_model
        ORDER BY bm25_raw ASC, c.id ASC
        LIMIT :candidate_limit
    ),
    bm25_ranked AS (
        SELECT chunk_id,
               ROW_NUMBER() OVER (ORDER BY bm25_raw ASC, chunk_id ASC) AS rank
        FROM bm25_top
    ),
    vec_filtered AS MATERIALIZED (
        SELECT c.id AS chunk_id, c.embedding
        FROM policy_chunks AS c
        WHERE c.embedding_model = :embedding_model
          AND c.embedding IS NOT NULL
    ),
    vec_top AS (
        SELECT v.chunk_id,
               (v.embedding <=> CAST(:query_embedding AS vector)) AS distance
        FROM vec_filtered AS v
        ORDER BY distance ASC, v.chunk_id ASC
        LIMIT :candidate_limit
    ),
    vec_ranked AS (
        SELECT chunk_id,
               ROW_NUMBER() OVER (ORDER BY distance ASC, chunk_id ASC) AS rank
        FROM vec_top
    ),
    rrf AS (
        SELECT COALESCE(b.chunk_id, v.chunk_id) AS chunk_id,
               COALESCE(1.0 / (:rrf_k + b.rank), 0.0)
               + COALESCE(1.0 / (:rrf_k + v.rank), 0.0) AS score
        FROM bm25_ranked AS b
        FULL OUTER JOIN vec_ranked AS v ON b.chunk_id = v.chunk_id
    )
    SELECT c.id AS chunk_id,
           c.doc_id,
           d.title,
           c.text,
           c.version,
           r.score
    FROM rrf AS r
    JOIN policy_chunks AS c ON c.id = r.chunk_id
    JOIN policy_documents AS d ON d.doc_id = c.doc_id
    ORDER BY r.score DESC, c.id ASC
    LIMIT :fetch_limit
    """
)


def _extract_query_tokens(query: str) -> list[str]:
    """Extract unique lowercase alphanumeric tokens, dropping common stopwords."""
    raw_tokens = list(dict.fromkeys(_TOKEN_RE.findall(query.lower())))
    if not raw_tokens:
        return []
    filtered = [token for token in raw_tokens if token not in _STOPWORDS]
    return filtered or raw_tokens


def is_short_query(query: str) -> bool:
    """Return True when the query contains between 1 and 4 distinct content tokens."""
    tokens = _extract_query_tokens(query)
    return 0 < len(tokens) <= 4


def build_tsquery_expression(query: str, *, max_or_terms: int = 64) -> str:
    """Build a safe OR-joined ``to_tsquery`` expression from user text.

    Using OR-joined stemmed tokens with ``ts_rank_cd(..., 32)`` gives reliable
    recall for both short phrases and long customer scenarios without failing
    to zero hits when a single prompt word is absent from a policy document.
    Every returned token matches ``[a-z0-9]+``, and the result is always passed
    as a bound SQL parameter.
    """
    if max_or_terms <= 0:
        raise ValueError("max_or_terms must be positive")
    tokens = _extract_query_tokens(query)
    if not tokens:
        return ""
    return " | ".join(tokens[:max_or_terms])


def format_vector_literal(embedding: Sequence[float]) -> str:
    """Format a dense embedding as a pgvector text literal."""
    if not embedding:
        raise ValueError("embedding must not be empty")
    parts: list[str] = []
    for value in embedding:
        if isinstance(value, bool):
            raise ValueError("embedding values must be finite numbers, not booleans")
        num = float(value)
        if not math.isfinite(num):
            raise ValueError("embedding values must be finite")
        parts.append(repr(num))
    return f"[{','.join(parts)}]"


def _dedupe_passages(passages: Sequence[PolicyPassage]) -> list[PolicyPassage]:
    """Keep the highest-scoring passage per document in descending score order."""
    best_by_doc: dict[str, PolicyPassage] = {}
    for passage in passages:
        existing = best_by_doc.get(passage.doc_id)
        if existing is None or passage.score > existing.score:
            best_by_doc[passage.doc_id] = passage
    return sorted(best_by_doc.values(), key=lambda p: (-p.score, p.chunk_id))


def _ensure_pg_textsearch(session: Session) -> None:
    """Raise RuntimeError if the ``pg_textsearch`` extension is not installed."""
    installed = session.execute(_CHECK_PG_TEXTSEARCH_SQL).scalar()
    if installed is None:
        raise RuntimeError(
            "pg_textsearch extension is not installed on this PostgreSQL database"
        )


class PostgresPolicyRetriever:
    """Retrieve policy passages from PostgreSQL using keyword, vector, or RRF search."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        mode: SearchMode = "hybrid_rrf",
        embedder: TextEmbedder | None = None,
        reranker: PassageReranker | None = None,
        rrf_k: int = 60,
        candidate_limit: int = 60,
        rerank_top_n: int = 30,
        dedupe_by_doc: bool = True,
        bm25_column: str = "text",
        bm25_index: str | None = None,
    ) -> None:
        if mode not in _VALID_MODES:
            raise ValueError(f"Unsupported search mode: {mode!r}")
        if rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        if candidate_limit <= 0:
            raise ValueError("candidate_limit must be positive")
        if rerank_top_n <= 0:
            raise ValueError("rerank_top_n must be positive")
        if mode in _VECTOR_MODES and embedder is None:
            raise ValueError(f"embedder is required for search mode {mode!r}")
        if bm25_column not in _ALLOWED_BM25_COLUMNS:
            raise ValueError(f"Unsupported bm25_column: {bm25_column!r}")
        if bm25_index is not None and not bm25_index.strip():
            raise ValueError("bm25_index must not be blank when provided")

        self._session_factory = session_factory
        self._mode = mode
        self._embedder = embedder
        self._reranker = reranker
        self._rrf_k = rrf_k
        self._candidate_limit = candidate_limit
        self._rerank_top_n = rerank_top_n
        self._dedupe_by_doc = dedupe_by_doc
        self._bm25_column = bm25_column
        self._bm25_index = bm25_index

    def _compute_fetch_limit(self, top_k: int) -> int:
        if self._reranker is not None:
            base = max(self._rerank_top_n, top_k)
            return max(base * 3, 90) if self._dedupe_by_doc else base
        if self._dedupe_by_doc:
            return max(top_k * 5, 50)
        return top_k

    def _embed_query(self, query: str) -> tuple[str, str]:
        embedder = cast(TextEmbedder, self._embedder)
        vector = embedder.embed_query(query)
        if len(vector) != embedder.dimensions:
            raise ValueError(
                f"embedder {embedder.model_name!r} returned {len(vector)} dimensions, "
                f"expected {embedder.dimensions}"
            )
        return embedder.model_name, format_vector_literal(vector)

    def search(self, query: str, *, top_k: int = 10) -> list[PolicyPassage]:
        """Search policy chunks and return up to ``top_k`` ranked passages."""
        if top_k < 0:
            raise ValueError("top_k must be non-negative")
        if top_k == 0 or not query.strip():
            return []

        tsquery_expr = build_tsquery_expression(query)
        if not tsquery_expr:
            return []

        fetch_limit = self._compute_fetch_limit(top_k)
        candidate_limit = max(self._candidate_limit, top_k)

        with self._session_factory() as session:
            if self._mode == "fts":
                result = session.execute(
                    _FTS_SQL,
                    {"tsquery_expr": tsquery_expr, "fetch_limit": fetch_limit},
                )
            elif self._mode == "vector":
                embedding_model, query_embedding = self._embed_query(query)
                result = session.execute(
                    _VECTOR_SQL,
                    {
                        "embedding_model": embedding_model,
                        "query_embedding": query_embedding,
                        "fetch_limit": fetch_limit,
                    },
                )
            elif self._mode == "hybrid_rrf":
                embedding_model, query_embedding = self._embed_query(query)
                result = session.execute(
                    _HYBRID_RRF_SQL,
                    {
                        "tsquery_expr": tsquery_expr,
                        "embedding_model": embedding_model,
                        "query_embedding": query_embedding,
                        "rrf_k": self._rrf_k,
                        "candidate_limit": candidate_limit,
                        "fetch_limit": fetch_limit,
                    },
                )
            elif self._mode == "bm25":
                _ensure_pg_textsearch(session)
                bm25_params: dict[str, object] = {
                    "bm25_query": query.strip(),
                    "fetch_limit": fetch_limit,
                }
                if self._bm25_index is not None:
                    bm25_params["bm25_index"] = self._bm25_index
                    result = session.execute(_BM25_WITH_INDEX_SQL, bm25_params)
                else:
                    result = session.execute(_BM25_SQL, bm25_params)
            else:
                _ensure_pg_textsearch(session)
                embedding_model, query_embedding = self._embed_query(query)
                hybrid_params: dict[str, object] = {
                    "bm25_query": query.strip(),
                    "embedding_model": embedding_model,
                    "query_embedding": query_embedding,
                    "rrf_k": self._rrf_k,
                    "candidate_limit": candidate_limit,
                    "fetch_limit": fetch_limit,
                }
                if self._bm25_index is not None:
                    hybrid_params["bm25_index"] = self._bm25_index
                    result = session.execute(_HYBRID_BM25_WITH_INDEX_RRF_SQL, hybrid_params)
                else:
                    result = session.execute(_HYBRID_BM25_RRF_SQL, hybrid_params)

            rows = result.mappings().all()

        candidates = [
            PolicyPassage(
                chunk_id=str(row["chunk_id"]),
                doc_id=str(row["doc_id"]),
                title=str(row["title"]),
                text=str(row["text"]),
                score=float(row["score"]),
                version=int(row["version"]),
            )
            for row in rows
        ]

        if self._dedupe_by_doc:
            candidates = _dedupe_passages(candidates)

        if self._reranker is not None:
            rerank_candidates = candidates[: self._rerank_top_n]
            if not rerank_candidates:
                return []
            return self._reranker.rerank(query, rerank_candidates, top_k=top_k)

        return candidates[:top_k]
