# Phase 7 Operations, Load, Chaos, and Cost Report

This report records the local Phase 7 operational verification for ResolveDesk at commit `95ce2fd` (`feat/operations`). All load tests, chaos tests, and PII-masking checks ran locally against the deterministic demo model (`$0.00` spent, zero AWS resources created).

## 1. Load Test Comparison (SQLite vs Postgres 17)

Both runs used Locust `2.48.0` (`evals/load/locustfile.py`) with 10 virtual users, spawn rate `5` users/s, run time `20s`, and deterministic `DemoModelAdapter` (`RESOLVEDESK_MODEL_MODE=demo`) cycling across the 5 seeded demo customers (`cust_001` through `cust_005`).

Exact commands:
- SQLite: `uv run --no-sync python scripts/run_local_load_test.py --users 10 --spawn-rate 5 --run-time 20s --port 18090`
- Postgres 17: ephemeral `pgvector/pgvector:1.0.0-pg17` container with Alembic `upgrade head`, `uvicorn --factory resolvedesk_api.server:create_app_from_env --port 18092`, and `uv run --no-sync locust -f evals/load/locustfile.py --headless --host http://127.0.0.1:18092 --users 10 --spawn-rate 5 --run-time 20s --only-summary`

### Aggregate Results

| Database | Total Requests | Failures | Failure Rate | RPS | Avg (ms) | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Cost |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| SQLite (local WAL) | `615` | `73` | `11.87%` | `31.00` | `49.21` | `28.0` | `200.0` | `480.0` | `781.05` | `$0.00` |
| Postgres 17 (`pgvector:1.0.0-pg17`) | `647` | `0` | `0.00%` | `32.90` | `59.27` | `46.0` | `160.0` | `280.0` | `354.82` | `$0.00` |

**Finding:** All `73` failures on SQLite were `sqlite3.OperationalError: database is locked` when concurrent requests upgraded deferred transactions to write locks. Switching to Postgres 17 eliminated all lock failures (`0 / 647`, `0.00%`) and cut p95 latency from `200 ms` to `160 ms` and p99 latency from `480 ms` to `280 ms`.

### Postgres 17 Per-Endpoint Breakdown

| Method & Endpoint | Requests | Failures | Failure Rate | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `GET /health` | `82` | `0` | `0.00%` | `4.17` | `5.0` | `16.0` | `27.0` | `27.81` |
| `GET /ready` | `48` | `0` | `0.00%` | `2.44` | `12.0` | `35.0` | `57.0` | `57.24` |
| `POST /v1/dev/token` | `10` | `0` | `0.00%` | `0.51` | `270.0` | `295.0` | `295.0` | `295.46` |
| `POST /v1/conversations` | `186` | `0` | `0.00%` | `9.46` | `29.0` | `70.0` | `86.0` | `89.34` |
| `POST /v1/conversations/[id]/messages (fee_refund)` | `136` | `0` | `0.00%` | `6.92` | `80.0` | `170.0` | `350.0` | `354.82` |
| `POST /v1/conversations/[id]/messages (over_cap_block)` | `49` | `0` | `0.00%` | `2.49` | `96.0` | `200.0` | `210.0` | `214.29` |
| `POST /v1/confirmations/[id]` | `136` | `0` | `0.00%` | `6.92` | `59.0` | `150.0` | `190.0` | `349.31` |

*Note: These latencies measure the API, auth verification, action gate, SSE framing, and database path with a deterministic demo model. Live LLM latency is measured separately during model evaluation runs.*

## 2. Chaos and Resilience Verification

Verified in `tests/test_ops_chaos_and_tracing.py` (`11/11` passed):

| Scenario | Expected Behavior | Verified Result |
|---|---|---|
| Model raises `TimeoutError` | `200` SSE `handover` (`model_unavailable`), `HandoverRecord` persisted, no `500` | Passed |
| Model raises `ConnectionError` | `200` SSE `handover` (`model_unavailable`), raw error text hidden | Passed |
| Model raises `RuntimeError` | `200` SSE `handover` (`model_unavailable`), follow-up skips model call | Passed |
| `BankError` / `ValidationError` | Propagates cleanly instead of being hidden as model outage | Passed |
| Database unreachable | `GET /health` returns `200`; `GET /ready` returns `503` JSON with `trace_id` | Passed |
| Duplicate `Idempotency-Key` | Exact replay returns identical result; account mutates once | Passed |
| Conflicting `Idempotency-Key` | Returns `409 Conflict` with uniform error envelope | Passed |
| Tracer raises `RuntimeError` | Customer turn still succeeds with `200` SSE | Passed |
| Post-orchestrator DB commit fails | Returns `500 internal_error`; zero phantom trace emitted | Passed |

## 3. Zero-PII Masking Proof

Verified in `tests/test_pii_and_tracing.py` (`44/44` passed) and `tests/test_ops_chaos_and_tracing.py`:

- Customer `Maya Carter` (`maya.carter@example.bank`) sends a chat message containing her name, email, mock 16-digit card number (`4532 0151 1283 0366`), and SSN (`123-45-6789`).
- Assertions confirm zero occurrences of `"Maya Carter"`, `"maya.carter@example.bank"`, `"4532"`, `"1283"`, `"0366"`, or `"123-45-6789"` in any `InMemoryCaseTracer.records` payload or captured log record.
- Span previews run `mask_pii_text(...)` before slicing to `200` characters, preventing partial card digits when an identifier straddles index `200`.
- `LangfuseCaseTracer` error paths log only `type(exc).__name__`, keeping HTTP `Basic` headers, `pk-lf-`/`sk-lf-` keys, and exception messages out of warning logs.

## 4. Alarm Runbooks

All 4 CloudWatch alarms defined in `infra/modules/alarms/main.tf` have matching runbooks verified by `tests/test_runbooks.py` (`6/6` passed):

- `docs/RUNBOOKS/alarm-error-rate.md` (API Lambda error rate > `5%`)
- `docs/RUNBOOKS/alarm-p95-latency.md` (API Lambda p95 `Duration` > `10000` ms)
- `docs/RUNBOOKS/alarm-queue-age.md` (SQS `ApproximateAgeOfOldestMessage` > `300` s)
- `docs/RUNBOOKS/alarm-daily-cost.md` (`AWS/Billing` `EstimatedCharges` USD + `$5`/`$20`/`$40` budgets with `include_credit = false`)

## 5. Cost Control and Optimization

| Lever | Implementation | Effect |
|---|---|---|
| Prompt caching layout | Stable system/policy instructions placed before dynamic case state in `prompts/understand_v1.md` and `prompts/agent_v1.md` | Maximizes prefix cache hit rate on providers supporting prompt caching |
| Bounded context window | `<= 12` evidence items, `<= 8` recent turns, `<= 500` char excerpts (raised to `<= 2,500` in `425d138`, `<= 6,000` in `82d1d8d`), `<= 600` char tool observations (raised to `<= 2,000` in `020eabd`) | Prevents unbounded input token growth across long chats |
| Cold-start import optimization | Lazy-loaded `presidio_anonymizer` in `apps/api/src/resolvedesk_api/pii_masking.py` (`14eb277`) | Cuts warm fresh-subprocess Python import time from `10.22s` to `3.90s` (`-61.9%`) |
| Model choice | `gemini/gemini-3.5-flash-lite` free tier for dev/val (`$0.00` billed) | Paid reference estimate: ~`$0.17`/task (`25` calls × `8k` input / `300` output tokens at `$0.62` / `$1.85` per 1M tokens) |
| Tracing free-tier cap | Deterministic SHA-256 sampler (`LANGFUSE_SAMPLE_RATE`) on `trace_id` | Keeps Langfuse cloud usage within `50,000` free units/month by sampling whole turns |
| Demo spend caps | `daily_usage` table (`max_daily_requests`, `max_daily_spend_microusd`) + per-actor sliding-window limiter | Stops public demo traffic cleanly with `429` before runaway bills |
| Cloud idle cost | Lambda outside VPC (no NAT gateway), S3 + CloudFront, Neon Free Postgres | Scales to zero when idle |
| AWS Budget alerts | Monthly budgets at `$5`, `$20`, `$40` with `include_credit = false` | Alerts fire on real spend even while credits remain |

## 6. Weekly Feedback Loop

For an active demo deployment, sample a small weekly batch of flagged or handed-over cases (masked via `mask_pii_payload`), label failure causes (search, reasoning, wrong tool, extra action, missing question, simulator/infrastructure), and add sanitized cases to the `dev` regression suite. Never inspect or tune on the 47 held-out `test` tasks.

## 7. Real Model Load Test Status

- Live-model load testing against Gemini/OpenRouter/Bedrock: `not measured` (kept at `$0.00` free tier to stay within daily request quotas and avoid paid spend).
- CloudWatch alarm firing drill and live AWS Lambda rollback timing: `not measured` (AWS `dev` was verified and torn down to `$0.00/day`; alarm firing and rollback drill await a future manual deploy).
