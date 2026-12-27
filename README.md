# ResolveDesk

ResolveDesk is an AI customer service agent for a fictional bank. Release 1 is chat only; Arabic and voice are Release 2 pending explicit approval.

## Status

The repository is in Phase 0 (foundation only). No agent logic or evaluation runs exist yet.

| Metric | Value | Notes |
|---|---|---|
| Pass^1 | not measured | Phase 0 foundation only |
| Wrong-action rate | not measured | Phase 0 foundation only |
| False blocks | not measured | Phase 0 foundation only |
| Cost per case | not measured | Phase 0 foundation only |
| p95 latency | not measured | Phase 0 foundation only |

## Repository Layout

```text
apps/api/                       FastAPI service package (resolvedesk_api)
apps/web/                       Web frontend placeholder
packages/core/                  Agent core package (resolvedesk_core)
packages/bank/                  Bank service package (resolvedesk_bank)
evals/                          Independent uv project for benchmark evaluation
infra/                          Infrastructure placeholder
prompts/                        Prompt files placeholder
tests/                          Unit, import boundary, and secret scan tests
docs/BRIEF.md                   One-page product brief
docs/DECISIONS/                 Architecture decision records (ADR-0001)
.github/workflows/ci.yml        GitHub Actions CI workflow
docker-compose.yml              Local Postgres with pgvector
.importlinter                   Import boundary rules for resolvedesk_core
.pre-commit-config.yaml         Local git hook configuration
```

## Quick Start

Requires Python 3.12 (pinned in `.python-version`) and `uv`.

```powershell
# Windows with Avast antivirus: set this if uv fails TLS checks with UnknownIssuer
$env:UV_SYSTEM_CERTS = "true"

# One-command local setup (uses uv.lock and 7-day exclude-newer policy)
uv sync --locked
```

`evals/` is an independent `uv` project with its own `pyproject.toml` and `.python-version`. It is outside the root workspace so benchmark dependencies do not affect the product lockfile.

## Verification Commands

Run these from the repository root:

```powershell
uv run ruff check .
uv run mypy packages apps
uv run lint-imports
uv run pytest
```

`tests/test_secret_scan.py` requires `gitleaks` v8.30.1 on `PATH`.

To set up and run pre-commit hooks:

```powershell
uv run pre-commit install
uv run pre-commit run --all-files
```

`.pre-commit-config.yaml` already sets `pass_filenames: false` on `gitleaks-system`. This works around an upstream `gitleaks` v8.30.1 hook bug where passing file paths fails with an argument-count error.

## Local Postgres with pgvector

Copy `.env.example` to `.env`, set `POSTGRES_PASSWORD` (matching the password in `DATABASE_URL`), and start the database:

```powershell
Copy-Item .env.example .env
# Edit .env and set POSTGRES_PASSWORD and DATABASE_URL
docker compose up -d
```

`docker-compose.yml` uses `pgvector/pgvector:1.0.0-pg17` with a `pg_isready` healthcheck.

- The container binds port `5432` to the host (`${POSTGRES_PORT:-5432}:5432`). Binding to `127.0.0.1` is a recommended local hardening change so Postgres is only reachable from localhost.
- Live container startup is `not measured` yet because Docker Desktop is stopped on this machine.

## CI and Security Notes

- `.github/workflows/ci.yml` runs on `pull_request` and `push` to `main` with `permissions: contents: read`.
- Every GitHub Action is pinned to a full 40-character commit SHA:
  - `actions/checkout` v7.0.1 (`3d3c42e5aac5ba805825da76410c181273ba90b1`)
  - `astral-sh/setup-uv` v10.4.2 (`36300bab3f61b84e19f32b6bd26b7897f3c7e951`)
- The CI job installs `gitleaks` v8.30.1 after checking its SHA-256 hash (`551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb`), then runs `uv sync --locked`, `ruff`, `mypy`, `lint-imports`, and `pytest`.
- `.importlinter` blocks `resolvedesk_core` from importing `fastapi`, `boto3`, `sqlalchemy`, and `langfuse`.
- `.github/workflows/actions.lock` was not generated locally because `gh extension install github/gh-actions-lock` failed with a local TLS CA verification error.

### GitHub Branch Protection Checklist for `main`

The repository has not been pushed to a remote yet. Apply these settings on `main` when a GitHub remote is created:

- [ ] Require a pull request before merging
- [ ] Require the `check` status check to pass
- [ ] Block force pushes
- [ ] Block branch deletion
