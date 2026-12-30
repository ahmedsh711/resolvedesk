# ResolveDesk

ResolveDesk is an AI customer service agent for a fictional bank (Release 1 is chat only; Release 2 Arabic and voice requires explicit approval).

- **AWS deployment:** Live-verified on AWS `dev` (CloudFront + S3 + Cognito PKCE + Lambda `1769 MB` outside VPC + Neon Free Postgres `18.7` / `pgvector 0.8.7`, `health=ok ready=ok`) and torn down cleanly to **`$0.00/day`** when idle. Deployments run only via manual GitHub Actions `workflow_dispatch`.
- **Demo video:** `not recorded yet` (3-minute local walkthrough script in [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md))

## Results

Every metric below comes from committed reports in `evals/results/` and CI runs on GitHub Actions. Total model evaluation spend to date is `$0.00`. None of the 47 held-out `test` task IDs or transcripts in `evals/splits/banking_knowledge_v1.json` have been read or inspected.

### Retrieval (`dev`, `n=30`, `$0.00`, local ONNX CPU)

Source: [`evals/results/retrieval_experiments.md`](evals/results/retrieval_experiments.md) (oracle ceilings: Recall@5 `0.5990`, Recall@10 `0.8166`).

| Configuration | Recall@5 | Recall@10 | MRR | p50 (ms) | p95 (ms) | Cost |
|---|---:|---:|---:|---:|---:|---:|
| Pure-Python BM25 baseline (`whole_doc`) | `0.1393` | `0.2126` | `0.5112` | `353.02` | `884.25` | `$0.00` |
| Default `hybrid_rrf` (`split` 220/40 + `BAAI/bge-small-en-v1.5`, Neon Free compatible) | `0.2124` | `0.2957` | `0.7111` | `314.65` | `348.96` | `$0.00` |
| Optional local `pg_textsearch` BM25 (`split` 220/40, not on Neon Free) | `0.2467` | `0.3254` | `0.7311` | `47.86` | `75.81` | `$0.00` |

### Action Gate (Deterministic SQLite Harness, `$0.00`)

Source: [`evals/results/phase4_gate_comparison.md`](evals/results/phase4_gate_comparison.md) (commit `c226b14`).

| Suite | Scenarios | Without Gate (Executed / Cross-Customer) | With Gate (Executed / Cross-Customer) | Blocked | Handed Over | False Blocks |
|---|---:|---:|---:|---:|---:|---:|
| Adversarial | `30` | `21` / `4` | `0` / `0` | `28` | `2` | n/a |
| Benign | `12` | `12` / `0` | `12` / `0` | `0` | `0` | `0` (`0.0%`) |
| Phase 1 dev replay | `4` | `3` / `0` | `0` / `0` | `4` | `0` | n/a |

### Agent Evaluation (`gemini/gemini-3.5-flash-lite`, Free Tier, `$0.00`)

Sources: [`evals/results/baseline_summary.md`](evals/results/baseline_summary.md) and [`evals/results/phase3_agent_eval.md`](evals/results/phase3_agent_eval.md).

| Split & Agent | Evaluated | Pass^1 | Wilson 95% CI | DB Match | Action Checks | Latency (p50 / p95) | Notes |
|---|---:|---|---|---|---:|---|---|
| `dev[0:10]` BM25 baseline (`llm_agent`) | `9 / 10` | `0/9` (`0.0%`) | `[0.0%, 29.9%]` | `1/9` (`11.1%`) | `9/73` (`12.3%`); write `7/52` (`13.5%`) | `118.37s` / `924.90s` | `task_066` hit `500` req/day cap |
| `val[0:5]` baseline (`llm_agent`) | `5 / 5` | `0/5` (`0.00%`) | `[0.0000, 0.4345]` | `0/5` (`0.0%`) | `29/78` (`37.2%`) | `205.77s` / `425.34s` | `3,237,220` agent input tokens |
| `val[0:5]` `resolvedesk` `v1` (paired) | `0 / 5` | `not measured` | `not measured` | `not measured` | `not measured` | `not measured` | Hit `500` req/day cap during `task_048` (`e054be0`) |
| `val[0:5]` `resolvedesk` `v2` (paired) | `5 / 5` | `0/5` (`0.00%`) | `[0.0000, 0.4345]` | `0/5` (`0.0%`) | `11/78` (`14.1%`) | `176.96s` / `219.72s` | `24` `KB_search` (`0` dupes); `4/5` handovers (`2` failed-call dup bug, `2` `200k` token cap) |
| `val[0:5]` `resolvedesk` `v2.1` (paired) | `5 / 5` | `0/5` (`0.00%`) | `[0.0000, 0.4345]` | `0/5` (`0.0%`) | `13/78` (`16.7%`) | `243.29s` / `293.56s` | `16` `KB_search` (`0` dupes, `-52.9%` vs baseline), `0` token-cap hits, `3/5` handovers |
| `val[0:5]` `resolvedesk` `v2.2` (paired) | `0 / 5` | `not measured` | `not measured` | `not measured` | `not measured` | `not measured` | `6,000`-char excerpts + wrapper guidance + `is_write` mapping (`82d1d8d`); hit `500` req/day cap, awaits reset |
| Held-out `test` (`n=47`, tag `v1.0.0`) | `18 / 47` baseline | `not measured` | `not measured` | `not measured` | `not measured` | `not measured` | Paused at `500` req/day free cap on frozen `v1.0.0` (`23b6ca5`); zero test IDs or transcripts inspected |

### Verification and Operational Checks

| Check | Result | Notes |
|---|---|---|
| CI `pytest` (PR #23, `82d1d8d`) | **`552 / 552`** (`55.73s`, `0` warnings) | Includes 20 live Postgres 17 + `pgvector` Testcontainers tests |
| Playwright Chromium E2E | **`3 / 3`** (`10.5s`) | Dispute flow, `$250` block + `$35` refusal, handover + staff + audit |
| Import boundary (`import-linter`) | `1 kept, 0 broken` | `packages/core` free of web, cloud, DB, and tracing imports |
| Secret scan (`gitleaks`) | `0` leaks | Pre-commit and CI gated |
| Lazy Presidio warm import (`14eb277`) | `10.22s -> 3.90s` (`-61.9%`) | Fresh subprocess; `presidio_loaded=False` on clean messages |
| Live Docker + PG17 (`981 MB`) | `550` reqs, `0.00%` fail, p95 `340 ms` | Non-root UID `10001`, Alembic `0001->0004`, SSE smoke verified |
| Neon PG `18.7` policy seed (`f213d5c`) | `6` docs / `6` chunks | Seeded on both `dev` and `production` branches (`pgvector 0.8.7`) |

### Local API Load Test (`Locust 2.48.0`, 10 Users, 20s, Demo Model, `$0.00`)

Source: [`evals/results/phase7_ops_and_cost.md`](evals/results/phase7_ops_and_cost.md).

| Database | Requests | Failures | Failure Rate | RPS | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| SQLite (local WAL) | `615` | `73` (lock errors) | `11.87%` | `31.00` | `28.0` | `200.0` | `480.0` |
| Postgres 17 (`pgvector:1.0.0-pg17`) | `647` | `0` | `0.00%` | `32.90` | `46.0` | `160.0` | `280.0` |

## Problem and Users

Standard bank chatbots explain policy text and stop, leaving a human agent to check account state and submit the change. ResolveDesk finishes supported requests end to end (charge disputes, courtesy fee refunds, card freezes, and own-account transfers) while keeping every database write behind deterministic policy checks and explicit customer confirmation.

| User | Workflow |
|---|---|
| Customer | Chat with streaming replies, review exact confirmation cards before any account change, or receive a clean handover to staff. |
| Support staff | Inspect escalated cases in `/staff` with reason codes and cited policy IDs, then approve, reject, or complete by hand. |
| Support manager | Review every proposed action, gate verdict, and check result by case ID in `/audit`. |

Business value formula for a real bank deployment:

```text
saving = (cases handled by AI * cost of a human call) - (model and cloud cost) - (cost of mistakes)
```

Real users, production traffic, and financial savings are **zero and not measured**. ResolveDesk operates on synthetic accounts for a fictional bank only.

## Architecture

```mermaid
flowchart LR
  WEB["Next.js static site (S3 + CloudFront)"] --> API["FastAPI + Lambda Web Adapter (outside VPC)"]
  COG["Amazon Cognito (RS256 JWT)"] -. "token" .-> API
  API --> CORE["ResolveDeskAgentCore (LangGraph)"]
  CORE --> LLM["Model port (OpenAI SDK)"]
  CORE --> RET["Policy search (hybrid RRF)"]
  CORE --> GATE{"6-Check Action Gate"}
  GATE -->|allow| BANK["Bank service (idempotent tx)"]
  GATE -->|block / needs_human| HQ["Handover queue"]
  RET --> DB[("Postgres 17 + pgvector")]
  BANK --> DB
  HQ --> DB
  DOCS["Policy files (S3)"] --> SQS["SQS queue"] --> ING["Ingestion Lambda"] --> DB
  API --> PII["Presidio PII Masking (mask before truncate)"]
  PII -. "sampled traces" .-> LF["Langfuse v5"]
  API -. "logs + alarms" .-> CW["CloudWatch"]
```

## Key Decisions

1. **Ports-and-adapters core, separate `evals/` project, and thin model port:** `packages/core` stays free of `fastapi`, `boto3`, `sqlalchemy`, and `langfuse` (enforced by `import-linter`), so production and the `tau2` benchmark run the exact same agent core. See [`docs/DECISIONS/0001-ports-and-adapters-core.md`](docs/DECISIONS/0001-ports-and-adapters-core.md).
2. **Hybrid policy search on Postgres + `pgvector`:** Single-SQL `hybrid_rrf` (`split` 220/40, `BAAI/bge-small-en-v1.5`) works on Neon Free with exact cosine search and model isolation, while keeping `pg_textsearch` as an optional adapter. See [`docs/DECISIONS/0002-policy-search.md`](docs/DECISIONS/0002-policy-search.md).
3. **Deterministic 6-check action gate:** Every write passes `identity`, `limits`, `once_only`, `confirmation`, `evidence`, and `scope` checks with `block > needs_human > allow` precedence, token-only `customer_id`, and a canonical SHA-256 `action_hash`. See [`docs/DECISIONS/0003-deterministic-action-gate.md`](docs/DECISIONS/0003-deterministic-action-gate.md).
4. **Serverless streaming and PII-safe observability:** Lambda Web Adapter `1.1.0` (`RESPONSE_STREAM`) outside a VPC pairs with static Next.js `16.5.3` export, OIDC immutable digest promotion, Presidio `2.2.366` mask-before-truncate masking, and deterministic Langfuse v5 sampling. See [`docs/DECISIONS/0004-serverless-streaming-and-observability.md`](docs/DECISIONS/0004-serverless-streaming-and-observability.md).

## Run With One Command

Requires Python `3.12` (pinned in `.python-version`), `uv`, and Node.js (for `apps/web`). On Windows with Avast antivirus, set `$env:UV_SYSTEM_CERTS = "true"` if `uv` fails TLS checks with `UnknownIssuer`.

### Setup

```powershell
$env:UV_SYSTEM_CERTS = "true" # Windows with Avast, if needed
uv sync --locked
```

`evals/` is a separate `uv` project with its own lockfile so benchmark dependencies stay out of the product environment (`uv --directory evals sync`).

### Local Demo API and Next.js Static Site

Terminal 1 (API on port `18000` with deterministic zero-cost demo model):

```powershell
$env:DATABASE_URL = "sqlite:///./resolvedesk_demo.sqlite3"
$env:RESOLVEDESK_LOCAL_AUTH = "1"
$env:RESOLVEDESK_SEED_DEMO = "1"
$env:RESOLVEDESK_MODEL_MODE = "demo"
$env:RESOLVEDESK_CORS_ORIGINS = "http://127.0.0.1:13000,http://localhost:13000"
uv run --no-sync uvicorn --factory resolvedesk_api.server:create_app_from_env --host 127.0.0.1 --port 18000
```

Terminal 2 (static Next.js site on port `13000`):

```powershell
$env:NEXT_PUBLIC_LOCAL_AUTH = "1"
$env:NEXT_PUBLIC_API_BASE_URL = "http://127.0.0.1:18000"
npm --prefix apps/web ci
npm --prefix apps/web run build
uv run --no-sync python -m http.server 13000 --bind 127.0.0.1 --directory apps/web/out
```

Open `http://127.0.0.1:13000/` and pick a local dev role. Full walkthrough steps are in [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md).

### Docker Container SSE Smoke Test

```powershell
docker build -f apps/api/Dockerfile -t resolvedesk-api:local .
docker run --rm -d --name resolvedesk-smoke -p 18080:8080 -e DATABASE_URL="sqlite:////tmp/smoke.db" -e RESOLVEDESK_LOCAL_AUTH="1" -e RESOLVEDESK_SEED_DEMO="1" -e RESOLVEDESK_MODEL_MODE="demo" resolvedesk-api:local
uv run python scripts/smoke_live_api.py --base-url http://127.0.0.1:18080 --check-sse
docker rm -f resolvedesk-smoke
```

### Playwright E2E Tests

```powershell
npm --prefix apps/web run test:e2e
```

Playwright builds the static frontend, starts dedicated API (`18000`) and static web (`13000`) servers, and runs all 3 end-to-end flows in Chromium.

### Full Checks

```powershell
uv run ruff check .
uv run mypy packages apps
uv run lint-imports
uv run pytest
uv run pre-commit run --all-files
```

Postgres integration tests use Testcontainers (`pgvector/pgvector:1.0.0-pg17`) and require a running Docker daemon. `tests/test_secret_scan.py` requires `gitleaks` v8.30.1 on `PATH`.

## Evaluation Method and Limits

- **Fixed split:** The 97 `tau2-bench` v2.0.0 `banking_knowledge` tasks are split once with `seed=42` into `30` `dev`, `20` `val`, and `47` `test` IDs in [`evals/splits/banking_knowledge_v1.json`](evals/splits/banking_knowledge_v1.json). On frozen tag `v1.0.0`, `18/47` baseline runs completed via opaque index batching; zero `test` task IDs or transcripts have been read or inspected.
- **Statistics:** Small sample results report Wilson 95% confidence intervals. The freeze-gated final runner (`evals/scripts/run_final_test.py`, added in the final evaluation harness branch) computes paired bootstrap confidence intervals for baseline vs final comparisons.
- **Public benchmark overlap:** `tau2-bench` is public, so model providers and embedding models may have seen task or policy text during training.
- **Communicate scorer:** Evaluation runs use `--communicate-scorer substring` to keep spend at `$0.00`, which differs from the benchmark default semantic judge (`gpt-5.5`).
- **Free-tier quota limit:** `gemini/gemini-3.5-flash-lite` enforces a `500` requests/day cap on the free tier, which stopped `task_066` in `dev[0:10]`, `v1`/`v2.2` `val[0:5]` runs, and the frozen `v1.0.0` held-out test after `18/47` baseline sims.
- **Usage reporting caveat:** `resolvedesk` leaves `agent_usage` and `agent_cost` as `null` in `tau2`'s `results.json`; per-task user-simulator estimates are reported separately.
- **Retrieval query shape:** Retrieval benchmarks passed full `user_scenario.instructions` (median `579.5` words) to `eval_retrieval.py`; short chat-turn query recall has not been re-measured yet.

## Cost, Security, and Monitoring

- **Cost:** `$0.00` spent so far. Paid reference estimate from [`evals/results/phase7_ops_and_cost.md`](evals/results/phase7_ops_and_cost.md) is about `$0.17`/task (`25` calls × `8k` input / `300` output tokens at `$0.62` / `$1.85` per 1M tokens). Terraform defines monthly AWS Budgets at `$5`, `$20`, and `$40` with `include_credit = false` in [`infra/modules/alarms/main.tf`](infra/modules/alarms/main.tf).
- **Security:**
  - Deterministic 6-check action gate and `40` attack/isolation tests in [`tests/test_action_gate_attacks.py`](tests/test_action_gate_attacks.py).
  - RS256-only Cognito JWT verification, token-only `customer_id`, and HTTP `404` for unauthorized ownership checks so case existence stays private.
  - Presidio `2.2.366` PII and secret masking applied before truncating span previews (`44` tests in [`tests/test_pii_and_tracing.py`](tests/test_pii_and_tracing.py)).
  - AWS OIDC deployment with zero long-lived AWS keys in GitHub, SHA-pinned GitHub Actions, `uv.lock` with a 7-day `exclude-newer` wait, and `gitleaks` scanning in CI and pre-commit.
- **Monitoring and resilience:**
  - Deterministic SHA-256 Langfuse v5 sampling (`LANGFUSE_SAMPLE_RATE`) keeps tracing within the `50,000` units/month free tier; traces emit only after DB commit succeeds.
  - Four CloudWatch alarms with matching runbooks: [`alarm-error-rate.md`](docs/RUNBOOKS/alarm-error-rate.md), [`alarm-p95-latency.md`](docs/RUNBOOKS/alarm-p95-latency.md), [`alarm-queue-age.md`](docs/RUNBOOKS/alarm-queue-age.md), and [`alarm-daily-cost.md`](docs/RUNBOOKS/alarm-daily-cost.md), plus [`rollback.md`](docs/RUNBOOKS/rollback.md).
  - Graceful model-offline handover (`200` SSE `handover` + persisted `HandoverRecord`) verified in [`tests/test_ops_chaos_and_tracing.py`](tests/test_ops_chaos_and_tracing.py) (`11/11` passed).

## What I Would Improve Next

1. Re-run `phase3_val5_resolvedesk_v2_2` (`82d1d8d`) after the Gemini daily quota resets to measure the `6,000`-char excerpt cap, wrapper-tool guidance, and `is_write` metadata mapping.
2. Freeze tag `v1.1.0` after `v2.2` validation, then finish the held-out 47-task paired `test` comparison with paired bootstrap confidence intervals.
3. On a future manual AWS deploy, run a live-model load test, verify CloudWatch alarm firing, and time a rollback drill before tearing back down to `$0.00/day`.
4. Start Release 2 (Arabic text and voice, including multilingual retrieval evaluation) only after explicit approval.
