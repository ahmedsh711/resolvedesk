# Phase 2 Retrieval Experiments (dev split only)

Controlled local retrieval comparison across chunking, exact `pgvector` cosine search, single-SQL hybrid RRF, `pg_textsearch` v1.0.0 BM25, and top-30 cross-encoder reranking. All runs used the 30 `dev` tasks only and cost `$0.00` via local ONNX `fastembed` (`0.10.0`) models on CPU.

## 1. Experiment Setup

- **Corpus:** 698 policy JSON documents from `tau2` `banking_knowledge` (content length: median 150.5 words, max 1,300 words; title + content: median 159.0 words, max 1,309 words).
  - `whole_doc` chunking: 698 chunks (1 per document, title prepended).
  - `split` chunking (`max_words=220`, `overlap_words=40`): 948 chunks (title prepended to each chunk).
- **Split:** 30 `dev` tasks from `evals/splits/banking_knowledge_v1.json`. Validation (20) and test (47) tasks were never read, inspected, or run.
  - Required docs per dev task: mean 11.07, min 1, max 30.
  - Oracle recall ceilings: Recall@5 = `0.5990`, Recall@10 = `0.8166`.
  - Query length in `eval_retrieval.py` (`user_scenario.instructions`): min 241 words, median 579.5 words, mean 628.2 words, max 1,226 words.
- **Git commit:** `fe5c8282f42335b4f8e7ee7eb1d3d6bb3c817e23` (existing pure-Python BM25 baseline raw JSON was recorded at `d0f3adba1fe6ee67e00843a44f65ca6c3a83b64d`).
- **Database:** Local Docker `pgvector/pgvector:1.0.0-pg17` on port 5432 for Steps 1–3 and 5; local image `resolvedesk-pg-textsearch-check:v1.0` (`vector 1.0.0`, `pg_textsearch 1.0.0`) on ephemeral port 5433 for Step 4.
- **Hardware and runtime:** Intel Core i5-12500H (16 logical cores). The laptop has an RTX 3050 4 GB GPU, but `onnxruntime 1.32.0` exposes `['AzureExecutionProvider', 'CPUExecutionProvider']`, so all embedding and reranking runs executed on CPU.
- **Total cost:** `$0.00`.
- **Contamination note:** `tau2` banking_knowledge is a public benchmark. Public embedding and reranker models may have seen parts of it during pre-training or fine-tuning.
- **Metrics note:** All runs below are retrieval-only (`eval_retrieval.py`, `top_k=10`). Agent end-to-end metrics (Pass^1, Pass^k, wrong-action rate, false blocks, correct blocks, handover rate, token count, confidence intervals) are `not measured` in this report.

### Model Download Note

- `Qwen/Qwen3-Embedding-0.6B-Q` (1024d, 1.12 GB, int8, 32,768-token context, requires `onnxruntime>=1.23`) was skipped after measuring Hugging Face download speed on `BAAI/bge-base-en-v1.5` (0.21 GB in 153 s, about 1.4 MB/s). At that rate, `Qwen3-Embedding-0.6B-Q` would need roughly 13 minutes for download alone before CPU embedding of 948 chunks, exceeding the 10-minute budget.
- `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384d, 0.22 GB, 128-token truncation, ~50 languages) ran as Model C instead.
- `fastembed` downloads models on first use inside `index_time_s`:
  - `BAAI/bge-small-en-v1.5` (0.067 GB): download 44 s; cached cold ingestion of 948 chunks took `88.17 s` on port 5432 (`rerank_minilm_l6` run).
  - `BAAI/bge-base-en-v1.5` (0.21 GB): download 153 s; total cold `index_time_s` `330.68 s`.
  - `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (0.22 GB): download 281 s; total cold `index_time_s` `348.58 s`.
  - `Xenova/ms-marco-MiniLM-L-6-v2` (0.08 GB): download 57 s.
  - `jinaai/jina-reranker-v1-tiny-en` (0.13 GB): download 39 s.
  - Re-runs against already-ingested embeddings had `index_time_s` between `0.06 s` and `0.14 s`.

### TLS Note (Windows / Avast)

Setting `SSL_CERT_FILE` to `C:\Users\Ahmed Al-Shobaki\.certs\local-root-ca.pem` (a single root cert, 1,526 bytes) caused `huggingface.co` downloads to fail with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`. Leaving `SSL_CERT_FILE` unset used the `.venv` `certifi` bundle and succeeded (`HTTP 200`, Amazon RSA 2048 M01).

## 2. Full Results Table (Every Run)

Oracle ceilings for every row: Recall@5 = `0.5990`, Recall@10 = `0.8166`. All runs evaluated `n=30` dev tasks with `top_k=10` and `cost_usd=0.00`.

| Run | Mode | Chunking | Model | Recall@5 | Recall@10 | MRR | p50 (ms) | p95 (ms) | Index (s) | Cost |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `retrieval_bm25_baseline` | `bm25_baseline` | `whole_doc` | `okapi-bm25-pure-python` | 0.1393 | 0.2126 | 0.5112 | 353.02 | 884.25 | 0.78 | $0.00 |
| `fts_whole_doc` | `fts` | `whole_doc` | `postgres-fts` | 0.0960 | 0.1732 | 0.5093 | 129.36 | 151.59 | 1.95 | $0.00 |
| `fts_split` | `fts` | `split` | `postgres-fts` | 0.1750 | 0.2596 | 0.5806 | 169.63 | 202.05 | 1.37 | $0.00 |
| `vec_bge_small` | `vector` | `split` | `BAAI/bge-small-en-v1.5` (384d) | 0.1743 | 0.2357 | 0.5729 | 150.25 | 162.91 | 129.19 | $0.00 |
| `vec_bge_base` | `vector` | `split` | `BAAI/bge-base-en-v1.5` (768d) | 0.0857 | 0.1391 | 0.3970 | 340.76 | 383.27 | 330.68 | $0.00 |
| `vec_multi_minilm_l12` | `vector` | `split` | `paraphrase-multilingual-MiniLM-L12-v2` (384d) | 0.0655 | 0.1156 | 0.3007 | 84.59 | 93.02 | 348.58 | $0.00 |
| `hybrid_rrf_bge_small` | `hybrid_rrf` | `split` | `BAAI/bge-small-en-v1.5` (`rrf_k=60`) | 0.2124 | 0.2957 | 0.7111 | 314.65 | 348.96 | 0.11 | $0.00 |
| `hybrid_rrf_bge_base` | `hybrid_rrf` | `split` | `BAAI/bge-base-en-v1.5` (`rrf_k=60`) | 0.1801 | 0.2406 | 0.7139 | 507.15 | 594.55 | 0.07 | $0.00 |
| `hybrid_rrf_multi_minilm_l12` | `hybrid_rrf` | `split` | `paraphrase-multilingual-MiniLM-L12-v2` (`rrf_k=60`) | 0.1477 | 0.2087 | 0.4894 | 256.46 | 362.34 | 0.14 | $0.00 |
| `bm25_pg_textsearch` | `bm25` | `split` | `pg-textsearch-bm25` (`k1=1.20, b=0.75`) | 0.2467 | 0.3254 | 0.7311 | 47.86 | 75.81 | 1.40 | $0.00 |
| `hybrid_bm25_rrf_bge_small` | `hybrid_bm25_rrf` | `split` | `BAAI/bge-small-en-v1.5` (`rrf_k=60`) | 0.2197 | 0.3040 | 0.6771 | 702.06 | 1240.29 | 193.10 | $0.00 |
| `rerank_minilm_l6` | `hybrid_rrf` | `split` | `BAAI/bge-small-en-v1.5` + `Xenova/ms-marco-MiniLM-L-6-v2` | 0.0881 | 0.1876 | 0.2976 | 2785.33 | 3031.15 | 88.17 | $0.00 |
| `rerank_jina_tiny` | `hybrid_rrf` | `split` | `BAAI/bge-small-en-v1.5` + `jinaai/jina-reranker-v1-tiny-en` | 0.0703 | 0.1619 | 0.3224 | 2743.03 | 2951.25 | 0.06 | $0.00 |

### Key Step-by-Step Deltas

- **Step 1 (Chunking):** `fts_split` (948 chunks) beat `fts_whole_doc` (698 chunks) by `+0.0790` Recall@5, `+0.0864` Recall@10, and `+0.0713` MRR, adding `+40.27 ms` p50 and `+50.46 ms` p95 latency. `split` became the base chunk strategy for Steps 2–5.
- **Step 2 (Vector models):** `BAAI/bge-small-en-v1.5` led all three embedding models on Recall@5 (`0.1743`), Recall@10 (`0.2357`), and MRR (`0.5729`). `BAAI/bge-base-en-v1.5` regressed despite 768 dimensions (all 948 vectors verified at 768 dims, 0 empty results, 23 unique top-1 docs). `paraphrase-multilingual-MiniLM-L12-v2` truncates at 128 input tokens, dropping most of the median 579.5-word dev queries.
- **Step 3 (Hybrid FTS + Vector RRF, `k=60`):** `hybrid_rrf_bge_small` beat `fts_split` by `+0.0374` Recall@5, `+0.0361` Recall@10, and `+0.1305` MRR, and beat `vec_bge_small` by `+0.0381` Recall@5, `+0.0600` Recall@10, and `+0.1382` MRR. It beat `hybrid_rrf_bge_base` on Recall@5 (`+0.0323`), Recall@10 (`+0.0551`), and p50 latency (`314.65 ms` vs `507.15 ms`), with nearly identical MRR (`0.7111` vs `0.7139`).

## 3. 698-Doc Ingestion Idempotency Check

Two `--verify-idempotency` runs confirmed that re-ingesting unchanged documents writes zero rows and skips all 698 documents:

- **`fts_whole_doc` (698 docs, 698 chunks, no embeddings):**
  - Pass 2 `IngestionStats`: `{"inserted": 0, "updated": 0, "skipped": 698, "deleted": 0, "chunks_written": 0}`, `passed: true`.
- **`vec_bge_small` (`split`, 698 docs, 948 chunks, `BAAI/bge-small-en-v1.5`):**
  - Pass 2 `IngestionStats`: `{"inserted": 0, "updated": 0, "skipped": 698, "deleted": 0, "chunks_written": 0}`, `passed: true`.

## 4. `pg_textsearch` v1.0.0 Check and Neon Free Compatibility

- **Startup requirement:** Running `CREATE EXTENSION pg_textsearch;` without preloading failed with:
  ```text
  ERROR:  pg_textsearch library not loaded. Add pg_textsearch to shared_preload_libraries and restart.
  CONTEXT:  PL/pgSQL function inline_code_block line 7 at RAISE
  ```
- **With `-c shared_preload_libraries=pg_textsearch`:** `vector 1.0.0` and `pg_textsearch 1.0.0` both loaded cleanly. `CREATE INDEX ix_policy_chunks_text_bm25 ON policy_chunks USING bm25 (text) WITH (text_config = 'english');` succeeded (`k1=1.20, b=0.75`). After ingestion, `bm25_dump_index` reported `total_docs: 948`, `total_len: 96089`, `avg_doc_len: 101.3597`, `Total terms: 3296`, `DSA total size: 4.00 MB`, and `EXPLAIN` confirmed `Index Scan using ix_policy_chunks_text_bm25`.
- **Measured results:**
  - `bm25_pg_textsearch` outperformed `hybrid_rrf_bge_small` by `+0.0343` Recall@5, `+0.0297` Recall@10, and `+0.0200` MRR, while running `6.57x` faster at p50 (`47.86 ms` vs `314.65 ms`) and `4.60x` faster at p95 (`75.81 ms` vs `348.96 ms`).
  - `hybrid_bm25_rrf_bge_small` regressed versus standalone `bm25_pg_textsearch` by `-0.0270` Recall@5, `-0.0214` Recall@10, and `-0.0540` MRR, and increased latency to `702.06 ms` p50 / `1240.29 ms` p95. Note that its cold ingestion (`193.10 s` with cached `bge-small`) was slower than `88.17 s` on port 5432; the cause was not isolated (incremental BM25 index updates and laptop CPU variance are both unverified possibilities).
- **Neon Free compatibility:** Neon Free supports `pgvector` and native PostgreSQL FTS (`tsvector` + GIN). `pg_search` is deprecated for new projects, and `pg_textsearch` is not offered on Neon Free. Do not depend on `pg_textsearch` for hosted deployments on Neon Free.
- **Cleanup:** Ephemeral container `rd-bm25-eval` was removed after Step 4 (`docker rm -f rd-bm25-eval`).

## 5. Reranker Latency vs Recall Tradeoff

Top-30 cross-encoder reranking over `hybrid_rrf_bge_small` candidates regressed sharply on both recall and CPU latency:

| Reranker (top-30) | Recall@5 (Delta) | Recall@10 (Delta) | MRR (Delta) | p50 ms (Delta) | p95 ms (Delta) | Tasks with R@5=0 | Tasks with MRR=0 |
|---|---|---|---|---|---|---|---|
| None (`hybrid_rrf_bge_small`) | 0.2124 (base) | 0.2957 (base) | 0.7111 (base) | 314.65 (base) | 348.96 (base) | 5 / 30 | 3 / 30 |
| `Xenova/ms-marco-MiniLM-L-6-v2` | 0.0881 (-0.1243) | 0.1876 (-0.1081) | 0.2976 (-0.4135) | 2785.33 (+2470.68, 8.85x) | 3031.15 (+2682.19, 8.69x) | 15 / 30 | 9 / 30 |
| `jinaai/jina-reranker-v1-tiny-en` | 0.0703 (-0.1421) | 0.1619 (-0.1338) | 0.3224 (-0.3887) | 2743.03 (+2428.38, 8.72x) | 2951.25 (+2602.29, 8.46x) | 15 / 30 | 9 / 30 |

**Sanity check on sort order:** On the short query `"How do I freeze my lost debit card?"`, `Xenova/ms-marco-MiniLM-L-6-v2` returned descending logit scores (`5.9583`, `5.1693`, `0.7878`, `-0.5936`, `-2.2443`), confirming the score sign and sort order are correct. The regression occurs when scoring 30 candidate chunks against long multi-sentence `user_scenario.instructions` persona queries (median 579.5 words).

## 6. Recommendation for ADR-0002

- **Recommended production default (Neon Free compatible):** `hybrid_rrf` (`rrf_k=60`) with `split` chunking (`max_words=220`, `overlap_words=40`, 948 chunks) and `BAAI/bge-small-en-v1.5` (384d, 0.067 GB). It is the best Neon-Free-compatible configuration measured (`Recall@5=0.2124`, `Recall@10=0.2957`, `MRR=0.7111`, `p50=314.65 ms`, `p95=348.96 ms`).
- **Keep `pg_textsearch` as an optional adapter only:** Locally it achieved the highest scores (`Recall@5=0.2467`, `Recall@10=0.3254`, `MRR=0.7311`, `p50=47.86 ms`, `p95=75.81 ms`), so keeping the `bm25` SQL path behind the extension check makes sense if ResolveDesk ever moves to a Postgres host offering `pg_textsearch`. It cannot be the default while targeting Neon Free.
- **Drop cross-encoder reranking for now:** Both tested rerankers cut Recall@5 by more than half, cut MRR by ~0.40, and added ~2.4 s p50 latency on CPU. Revisit only if short-query evaluations later show a precision gap.
- **Evaluation caveat:** `eval_retrieval.py` evaluates long full-scenario instructions (median 579.5 words). Measure short chat-turn queries in a future pass before changing embedding models or adding a reranker.

## 7. Reproducible Commands

```powershell
# Default Postgres 17 + pgvector
docker compose up -d --wait
$env:DATABASE_URL = "postgresql+psycopg://resolvedesk:resolvedesk@localhost:5432/resolvedesk"
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"
uv run alembic -c packages/bank/alembic.ini upgrade head

# Step 1: Chunking
uv run python evals/scripts/eval_retrieval.py --mode fts --chunk-strategy whole_doc --top-k 10 --verify-idempotency --output-json evals/results/raw/fts_whole_doc.json
uv run python -c "import psycopg; psycopg.connect('postgresql://resolvedesk:resolvedesk@localhost:5432/resolvedesk', autocommit=True).execute('TRUNCATE TABLE policy_chunks, policy_documents CASCADE')"
uv run python evals/scripts/eval_retrieval.py --mode fts --chunk-strategy split --max-words 220 --overlap-words 40 --top-k 10 --output-json evals/results/raw/fts_split.json

# Steps 2 and 3: Vector + Hybrid RRF (truncate before each new embedding model)
uv run python -c "import psycopg; psycopg.connect('postgresql://resolvedesk:resolvedesk@localhost:5432/resolvedesk', autocommit=True).execute('TRUNCATE TABLE policy_chunks, policy_documents CASCADE')"
uv run python evals/scripts/eval_retrieval.py --mode vector --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-small-en-v1.5 --top-k 10 --verify-idempotency --output-json evals/results/raw/vec_bge_small.json
uv run python evals/scripts/eval_retrieval.py --mode hybrid_rrf --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-small-en-v1.5 --rrf-k 60 --top-k 10 --output-json evals/results/raw/hybrid_rrf_bge_small.json

uv run python -c "import psycopg; psycopg.connect('postgresql://resolvedesk:resolvedesk@localhost:5432/resolvedesk', autocommit=True).execute('TRUNCATE TABLE policy_chunks, policy_documents CASCADE')"
uv run python evals/scripts/eval_retrieval.py --mode vector --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-base-en-v1.5 --top-k 10 --output-json evals/results/raw/vec_bge_base.json
uv run python evals/scripts/eval_retrieval.py --mode hybrid_rrf --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-base-en-v1.5 --rrf-k 60 --top-k 10 --output-json evals/results/raw/hybrid_rrf_bge_base.json

uv run python -c "import psycopg; psycopg.connect('postgresql://resolvedesk:resolvedesk@localhost:5432/resolvedesk', autocommit=True).execute('TRUNCATE TABLE policy_chunks, policy_documents CASCADE')"
uv run python evals/scripts/eval_retrieval.py --mode vector --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 --top-k 10 --output-json evals/results/raw/vec_multi_minilm_l12.json
uv run python evals/scripts/eval_retrieval.py --mode hybrid_rrf --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 --rrf-k 60 --top-k 10 --output-json evals/results/raw/hybrid_rrf_multi_minilm_l12.json

# Step 4: pg_textsearch v1.0.0 on ephemeral port 5433
docker run -d --name rd-bm25-eval -e POSTGRES_USER=resolvedesk -e POSTGRES_PASSWORD=resolvedesk -e POSTGRES_DB=resolvedesk -p 5433:5432 resolvedesk-pg-textsearch-check:v1.0 -c shared_preload_libraries=pg_textsearch
docker exec rd-bm25-eval psql -U resolvedesk -d resolvedesk -c "CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_textsearch;"
$env:DATABASE_URL = "postgresql+psycopg://resolvedesk:resolvedesk@localhost:5433/resolvedesk"
uv run alembic -c packages/bank/alembic.ini upgrade head
docker exec rd-bm25-eval psql -U resolvedesk -d resolvedesk -c "CREATE INDEX ix_policy_chunks_text_bm25 ON policy_chunks USING bm25 (text) WITH (text_config = 'english');"
uv run python evals/scripts/eval_retrieval.py --mode bm25 --bm25-index ix_policy_chunks_text_bm25 --chunk-strategy split --max-words 220 --overlap-words 40 --top-k 10 --output-json evals/results/raw/bm25_pg_textsearch.json
uv run python evals/scripts/eval_retrieval.py --mode hybrid_bm25_rrf --bm25-index ix_policy_chunks_text_bm25 --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-small-en-v1.5 --rrf-k 60 --top-k 10 --output-json evals/results/raw/hybrid_bm25_rrf_bge_small.json
docker rm -f rd-bm25-eval

# Step 5: Top-30 cross-encoder rerankers (port 5432)
$env:DATABASE_URL = "postgresql+psycopg://resolvedesk:resolvedesk@localhost:5432/resolvedesk"
uv run python -c "import psycopg; psycopg.connect('postgresql://resolvedesk:resolvedesk@localhost:5432/resolvedesk', autocommit=True).execute('TRUNCATE TABLE policy_chunks, policy_documents CASCADE')"
uv run python evals/scripts/eval_retrieval.py --mode hybrid_rrf --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-small-en-v1.5 --rrf-k 60 --reranker-model Xenova/ms-marco-MiniLM-L-6-v2 --rerank-top-n 30 --top-k 10 --output-json evals/results/raw/rerank_minilm_l6.json
uv run python evals/scripts/eval_retrieval.py --mode hybrid_rrf --chunk-strategy split --max-words 220 --overlap-words 40 --embedding-model BAAI/bge-small-en-v1.5 --rrf-k 60 --reranker-model jinaai/jina-reranker-v1-tiny-en --rerank-top-n 30 --top-k 10 --output-json evals/results/raw/rerank_jina_tiny.json

# Cleanup
docker compose down
```
