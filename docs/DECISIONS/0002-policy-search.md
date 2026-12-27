# ADR-0002: Policy Search Strategy, Chunking, and Ingestion

- **Status:** Accepted
- **Date:** 2026-12-27
- **References:** `evals/results/retrieval_experiments.md`, `packages/bank/src/resolvedesk_bank/policy_search.py`, `packages/bank/src/resolvedesk_bank/policy_ingestion.py`

## Context

ResolveDesk answers banking questions from 698 policy JSON documents in the `tau2` `banking_knowledge` corpus (content median 150.5 words, max 1,300 words; title plus content median 159.0 words, max 1,309 words). We need policy retrieval that runs on Postgres, works on Neon Free for hosted deployments, and avoids paying for external embedding or reranking APIs during Release 1.

We ran controlled retrieval experiments on the 30 `dev` tasks from `evals/splits/banking_knowledge_v1.json` (`top_k=10`). All runs cost `$0.00` using local ONNX `fastembed` (`0.10.0`) models on CPU. On those 30 tasks, each task requires a mean of 11.07 documents (min 1, max 30), so the oracle recall ceilings are Recall@5 `0.5990` and Recall@10 `0.8166`. Validation (20) and test (47) tasks were never read, inspected, or run.

The evaluation script (`evals/scripts/eval_retrieval.py`) sends the full `user_scenario.instructions` text as the query (min 241 words, median 579.5 words, mean 628.2 words, max 1,226 words). In addition, `tau2` is a public benchmark, so public embedding and reranker models may have seen parts of it during pre-training.

## Decision

### 1. Default search: `hybrid_rrf` with `split` chunking and `BAAI/bge-small-en-v1.5`

The production default is single-SQL `hybrid_rrf` (`rrf_k=60`), combining PostgreSQL native FTS (`tsvector` + GIN) and `pgvector` cosine similarity. It works on Neon Free without extra server extensions.

- **Chunking:** `split` with `max_words=220` and `overlap_words=40`, with the document title prepended to each chunk. This produces 948 chunks from the 698 policy documents.
- **Embedding model:** `BAAI/bge-small-en-v1.5` (384 dimensions, 0.067 GB).
- **Measured dev results (`n=30`, `$0.00`):** Recall@5 `0.2124`, Recall@10 `0.2957`, MRR `0.7111`, p50 `314.65 ms`, p95 `348.96 ms`.

Splitting long policy documents improved FTS recall: `fts_split` beat `fts_whole_doc` on Recall@5 (`0.1750` vs `0.0960`), Recall@10 (`0.2596` vs `0.1732`), and MRR (`0.5806` vs `0.5093`). Combining FTS and vector search via RRF beat `fts_split`, standalone `vec_bge_small` (Recall@5 `0.1743`, Recall@10 `0.2357`, MRR `0.5729`), and the pure-Python Okapi BM25 baseline (Recall@5 `0.1393`, Recall@10 `0.2126`, MRR `0.5112`, p50 `353.02 ms`, p95 `884.25 ms`).

### 2. Exact vector search with model isolation

At 948 chunks, exact `<=>` cosine distance search is fast enough that we do not add an approximate vector index (HNSW or IVFFlat) yet. Every row in `policy_chunks` stores its `embedding_model`, and both `_VECTOR_SQL` and `_HYBRID_RRF_SQL` filter `embedding_model` inside a `MATERIALIZED` CTE before applying `<=>`. This prevents mixed-dimension vectors from colliding or leaking across models.

### 3. Keep `pg_textsearch` BM25 as an optional adapter

Locally, `pg_textsearch` v1.0.0 BM25 (`k1=1.20, b=0.75`) on `split` chunks achieved the best overall scores: Recall@5 `0.2467`, Recall@10 `0.3254`, MRR `0.7311`, p50 `47.86 ms`, and p95 `75.81 ms`. However, it requires `shared_preload_libraries=pg_textsearch` and is not offered on Neon Free (`pg_search` is also deprecated for new Neon projects). We keep the `bm25` SQL path behind the `pg_extension` check as an optional adapter for future self-hosted Postgres deployments, and use `hybrid_rrf` as the default.

### 4. Skip cross-encoder reranking in Release 1

Reranking is disabled by default. Top-30 CPU reranking over `hybrid_rrf_bge_small` candidates regressed recall and added roughly 2.4 seconds to median latency on the dev split. We will revisit reranking only if short chat-turn evaluations show a precision gap.

### 5. Idempotent ingestion with SHA-256 content hashes

`compute_content_hash` hashes `title`, `content`, `chunk_strategy`, `embedding_model`, and split parameters (`max_words`, `overlap_words`) using SHA-256. Re-ingesting unchanged files skips them with zero database writes and zero embedder calls. We verified this on all 698 documents in both `whole_doc` and `split` modes: pass 2 reported `inserted: 0`, `updated: 0`, `skipped: 698`, `deleted: 0`, `chunks_written: 0`.

## Alternatives Considered

- **Whole-document chunking (`fts_whole_doc`, 698 chunks):** Simpler than splitting, with lower latency (p50 `129.36 ms`, p95 `151.59 ms`). Rejected because it dropped Recall@5 by `0.0790` (`0.0960` vs `0.1750`), Recall@10 by `0.0864` (`0.1732` vs `0.2596`), and MRR by `0.0713` (`0.5093` vs `0.5806`) compared to `fts_split`.
- **FTS-only (`fts_split`) or pure-Python BM25 baseline:** Both avoid embedding calls. Rejected because `hybrid_rrf_bge_small` beat `fts_split` by `+0.0374` Recall@5, `+0.0361` Recall@10, and `+0.1305` MRR, and beat the pure-Python BM25 baseline (`R@10 0.2126`, `MRR 0.5112`, `p95 884.25 ms`) on every measured metric.
- **`pg_textsearch` v1.0.0 as default (`bm25` and `hybrid_bm25_rrf`):** Standalone `bm25_pg_textsearch` scored highest locally (`R@5 0.2467`, `R@10 0.3254`, `MRR 0.7311`, `p50 47.86 ms`, `p95 75.81 ms`). It cannot be the default while targeting Neon Free because Neon Free lacks `pg_textsearch` and has deprecated `pg_search` for new projects. Combining it with vectors (`hybrid_bm25_rrf_bge_small`) regressed against standalone BM25 (`R@5 0.2197`, `R@10 0.3040`, `MRR 0.6771`, `p50 702.06 ms`, `p95 1240.29 ms`).
- **Larger or multilingual embedding models:**
  - `BAAI/bge-base-en-v1.5` (768d, 0.21 GB) regressed on standalone vector (`R@5 0.0857`, `R@10 0.1391`, `MRR 0.3970`) and trailed in hybrid mode (`R@10 0.2406` vs `0.2957`) with higher p50 latency (`507.15 ms` vs `314.65 ms`).
  - `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384d, 0.22 GB) truncates input at 128 tokens, dropping most of the median 579.5-word dev queries. It scored `R@10 0.1156` in vector mode and `R@10 0.2087` in hybrid mode (`MRR 0.4894`).
  - `Qwen/Qwen3-Embedding-0.6B-Q` (1024d, 1.12 GB) was skipped after measuring ~1.4 MB/s Hugging Face download speed (~13 minutes for download alone before CPU embedding). Revisit it in Release 2 (Arabic) or when hosted on GPU or Bedrock.
- **Top-30 cross-encoder reranking:**
  - `Xenova/ms-marco-MiniLM-L-6-v2` dropped Recall@5 by `-0.1243` (`0.0881`), Recall@10 by `-0.1081` (`0.1876`), and MRR by `-0.4135` (`0.2976`), with p50 `2785.33 ms` (`+2470.68 ms`) and p95 `3031.15 ms` (`+2682.19 ms`).
  - `jinaai/jina-reranker-v1-tiny-en` dropped Recall@5 by `-0.1421` (`0.0703`), Recall@10 by `-0.1338` (`0.1619`), and MRR by `-0.3887` (`0.3224`), with p50 `2743.03 ms` (`+2428.38 ms`) and p95 `2951.25 ms` (`+2602.29 ms`).
  - A sanity check on `"How do I freeze my lost debit card?"` confirmed descending logit score order is correct (`5.9583`, `5.1693`, `0.7878`, `-0.5936`, `-2.2443`), so the drop comes from scoring long persona instructions against 30 chunks.

## Consequences

- **Positive:**
  - The default search path runs on Neon Free and local `pgvector` Postgres with no extra extensions and zero API cost.
  - `hybrid_rrf` with `BAAI/bge-small-en-v1.5` has `314.65 ms` median latency (`348.96 ms` p95) while outperforming FTS-only, vector-only, and pure-Python BM25.
  - Exact `<=>` search with a `MATERIALIZED` CTE on `embedding_model` keeps queries simple and prevents cross-model errors.
  - SHA-256 content hashing avoids duplicate writes and redundant embedding calls during re-ingestion.
  - Keeping the `pg_textsearch` adapter preserves a drop-in upgrade path if hosting moves to a Postgres provider that supports `pg_textsearch`.
- **Negative:**
  - The evaluation used long full-scenario instructions (median 579.5 words), which differ from short user chat turns. We must re-measure on short chat queries in Phase 3 before changing models, adding an approximate vector index, or re-testing rerankers.
  - All runs measured retrieval only; end-to-end agent metrics (Pass^1, Pass^k, wrong-action rate, handover rate) are `not measured`.
  - English-only `BAAI/bge-small-en-v1.5` does not cover Arabic queries; Release 2 will need a multilingual model such as `Qwen3-Embedding-0.6B-Q` or a hosted embedding service.
  - Local `pg_textsearch` outperforms the Neon-Free-compatible default by `+0.0297` Recall@10 and `6.57x` p50 latency, leaving that gain unused until hosting changes.
  - Approximate vector indexing (HNSW/IVFFlat) will be needed if the policy corpus grows well past 948 chunks.
