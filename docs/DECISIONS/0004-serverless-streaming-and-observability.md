# ADR-0004: Serverless Streaming, Deployment Promotion, and PII-Safe Observability

- **Status:** Accepted
- **Date:** 2026-12-28
- **References:** `evals/results/phase7_ops_and_cost.md`, `apps/api/Dockerfile`, `apps/api/src/resolvedesk_api/pii_masking.py`, `apps/api/src/resolvedesk_api/tracing.py`, `infra/modules/api/main.tf`, `infra/modules/alarms/main.tf`, `.github/workflows/deploy.yml`, `docs/RUNBOOKS/rollback.md`

## Context

ResolveDesk needs a public demo architecture that stays near zero cost when idle, streams server-sent events (SSE) from Python FastAPI, deploys through repeatable infrastructure as code, and records operational traces without leaking customer PII or API keys.

Two platform constraints shaped the design:

1. AWS App Runner closed to new customers on 30 April 2026.
2. AWS Lambda Function URLs do not support response streaming inside a VPC, and placing Lambda in a private VPC for a demo adds NAT gateway cost.

## Decision

### 1. FastAPI container on Lambda with Lambda Web Adapter (`RESPONSE_STREAM`) outside VPC

The API runs as a multi-stage non-root container (`apps/api/Dockerfile`, UID `10001`) bundling AWS Lambda Web Adapter `1.1.0` with `AWS_LWA_INVOKE_MODE=response_stream`, `AWS_LWA_READINESS_CHECK_PATH=/health`, and port `8080`. The Terraform module (`infra/modules/api/main.tf`) leaves the function outside a VPC so Function URL streaming works with zero NAT gateway spend.

Local Docker verification measured a `977MB` image running as UID `10001` with `boto3` `1.45.5` (up from `897MB` in Phase 6 before adding Langfuse, OpenTelemetry, Presidio, and `boto3`), and `scripts/smoke_live_api.py --check-sse` confirmed live SSE events (`delta`, `confirmation_required`, `done`).

### 2. Static Next.js export on S3/CloudFront and Neon Free Postgres

The frontend (`apps/web/`) uses Next.js `16.5.3` static export, React `19.3.1`, and Tailwind CSS `4.3.5`, deployed to S3 behind CloudFront (`infra/modules/site/main.tf`). The hosted database target is Neon Free Postgres with `pgvector` and native full-text search (see ADR-0002).

Under concurrent local load (`Locust 2.48.0`, 10 users, 20s, demo model), Postgres 17 handled `647` requests with `0` failures (`0.00%`, `32.90 RPS`, p50 `46.0 ms`, p95 `160.0 ms`, p99 `280.0 ms`), while local SQLite WAL produced `615` requests with `73` lock failures (`11.87%`, `31.00 RPS`, p50 `28.0 ms`, p95 `200.0 ms`, p99 `480.0 ms`).

### 3. OIDC CI/CD with build-once immutable digest promotion

`.github/workflows/deploy.yml` uses SHA-pinned GitHub Actions and AWS OIDC (`infra/bootstrap/oidc-and-state/main.tf`) with no long-lived AWS keys in GitHub. Terraform state lives in S3 with native locking (`use_lockfile = true`). Pull requests run `terraform plan`; merges to `main` build the container image once, deploy the immutable image digest to `dev`, run smoke checks and a short eval gate, and require manual approval before promoting the same digest to `prod`. Rollback steps live in `docs/RUNBOOKS/rollback.md`.

### 4. Presidio mask-before-truncate PII masking and sampled Langfuse v5 tracing

Customer messages and metadata pass through `mask_pii_payload` / `mask_pii_text` (`apps/api/src/resolvedesk_api/pii_masking.py`), backed by Presidio `AnonymizerEngine` (`presidio-anonymizer 2.2.366`) plus deterministic regex recognizers for secrets (`Bearer`, `Basic`, `pk-lf-`/`sk-lf-`, `AIza`, `AQ.`, `sk-`, quoted/unquoted `key=`/`api_key=`), emails, SSNs, spaced IBANs, card numbers, and phone numbers. Span previews mask text first and truncate to `200` characters afterward so partial identifiers cannot leak across the cut boundary.

`LangfuseCaseTracer` (`apps/api/src/resolvedesk_api/tracing.py`) emits OpenTelemetry spans to Langfuse v5 (`5.3.0`) after the database commit succeeds, so failed commits never create phantom traces. It samples whole turns deterministically using SHA-256 on `trace_id` (`LANGFUSE_SAMPLE_RATE`) to stay within Langfuse's free-tier quota (`50,000` units/month). Warning logs emit only `type(exc).__name__` to keep credentials and exception URLs out of logs.

### 5. Graceful model-offline handover and CloudWatch alarms

When the model adapter raises `TimeoutError`, `ConnectionError`, or `RuntimeError`, the API responds with HTTP `200`, streams an SSE `handover` event (`model_unavailable`), and persists a `HandoverRecord` in the database while hiding raw provider error text. Domain errors (`BankError`, `ValidationError`) propagate normally.

`infra/modules/alarms/main.tf` defines three monthly AWS Budgets (`$5`, `$20`, `$40`, `include_credit = false`) and four CloudWatch alarms with matching runbooks:

- `docs/RUNBOOKS/alarm-error-rate.md` (API Lambda error rate > `5%`)
- `docs/RUNBOOKS/alarm-p95-latency.md` (API Lambda p95 duration > `10000` ms)
- `docs/RUNBOOKS/alarm-queue-age.md` (SQS `ApproximateAgeOfOldestMessage` > `300` s)
- `docs/RUNBOOKS/alarm-daily-cost.md` (`AWS/Billing` `EstimatedCharges` USD)

## Alternatives Considered

- **AWS App Runner:** Closed to new customers on 30 April 2026. Rejected.
- **ECS Express Mode / Fargate service:** Better for steady traffic, but does not scale to zero when idle. Rejected for a low-traffic demo.
- **Lambda inside a private VPC:** Blocks Function URL response streaming and requires NAT gateway spend. Rejected for Release 1; revisit with private networking for bank production.
- **Server-rendered Next.js hosting (for example Vercel or a Node Lambda):** Adds runtime complexity and extra moving parts. Static export on S3/CloudFront fits the API-driven chat, staff console, and audit pages.
- **Rebuilding the container image for `prod`:** Breaks parity with the image tested in `dev`. Rejected in favor of promoting the exact immutable digest.
- **Truncating span previews before PII masking:** Shorter inputs are slightly faster to scan, but slicing at index `200` leaves partial card digits or secrets exposed. Rejected in favor of mask-before-truncate.

## Consequences

- **Positive:**
  - Zero idle compute cost and zero NAT gateway cost once deployed.
  - All three Terraform roots validate locally (`hashicorp/terraform:1.16.5`, `hashicorp/aws v6.75.0`).
  - Postgres 17 eliminated all `73` SQLite lock failures (`0/647` failures) and reduced p95 latency from `200.0 ms` to `160.0 ms` and p99 from `480.0 ms` to `280.0 ms`.
  - `tests/test_pii_and_tracing.py` (`44/44` passed) and `tests/test_ops_chaos_and_tracing.py` (`11/11` passed) confirm zero PII leaks, masked-before-truncate previews, no phantom traces after failed commits, and graceful model-offline handovers.
  - `tests/test_runbooks.py` (`6/6` passed) keeps all four alarm runbooks aligned with Terraform.
- **Negative:**
  - AWS deployment, live CloudWatch alarm firing, live-model load testing, and a timed rollback drill remain `not measured` because no AWS resources have been created yet (`$0.00` spent).
  - Lambda cold starts and Neon Free scale-to-zero sleep (after 5 minutes idle) will add first-request latency on a live demo.
  - Static Next.js 16.5.3 export writes nested `__next.<route>/__PAGE__.txt` files while `<Link>` prefetches dot-separated paths; `prefetch={false}` avoids noisy 404s during navigation, and CloudFront routing should be verified after deploy.
  - The local API container image is `977MB` due to Python scientific/runtime dependencies (including `boto3`, Presidio, and OpenTelemetry) in the API venv; trimming unused packages is a future size improvement.
