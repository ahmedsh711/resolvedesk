# ResolveDesk AWS and Neon Bootstrap Runbook

This runbook covers the one-time setup to deploy ResolveDesk on AWS and Neon Free Postgres from a Windows PowerShell 5.1 terminal. Follow these steps in order before triggering the first GitHub Actions deploy.

## Prerequisites and Safety

Complete these checks before running any Terraform or AWS CLI command:

1. **Turn on AWS root account MFA.** Sign in to the AWS Console as root, enable a hardware or authenticator-app MFA device under Security Credentials, and do not use root keys for daily work.
2. **Enable billing alerts (optional before Step 4, required for CloudWatch cost alarms).** In the AWS Billing and Cost Management console (Preferences), enable **Receive Billing Alerts** so `AWS/Billing` metrics appear in `us-east-1`.
3. **Install required tools:**
   - AWS CLI v2:
     ```powershell
     winget install Amazon.AWSCLI
     ```
     Restart PowerShell after installing so `aws` is on `PATH`. If you prefer not to install the CLI locally, run the `aws` commands inside AWS CloudShell instead.
   - Docker Desktop (for running Terraform without installing it locally), or local Terraform `1.16.5`.
   - GitHub CLI (`gh`), authenticated with access to `ahmedsh711/resolvedesk`:
     ```powershell
     gh auth status
     ```
   - `uv` for running database migrations, seeding, and smoke checks.
4. **Sign in to AWS locally.** Use an IAM user or IAM Identity Center (SSO) role with permission to create bootstrap resources:
   ```powershell
   aws sso login
   ```
   Or configure a temporary IAM CLI profile with:
   ```powershell
   aws configure
   ```
   Never paste access keys, secret keys, session tokens, or database passwords into chat, `.env` files, or Git commits.
5. **Confirm your active AWS identity and region:**
   ```powershell
   aws sts get-caller-identity
   $env:AWS_REGION = "us-east-1"
   ```
   Check that `Account` matches the intended account (for example, `123456789012` is only a placeholder in this document) before creating anything.

## Step 1: One-Time Terraform Bootstrap (`infra/bootstrap/oidc-and-state`)

The bootstrap root creates the shared resources that GitHub Actions needs before deploying `dev` or `prod`:

- A private, versioned, AES-256 encrypted S3 bucket for Terraform remote state using native S3 locking (`use_lockfile = true`; no DynamoDB lock table is needed).
- The GitHub Actions OIDC identity provider (`https://token.actions.githubusercontent.com`). If your account already has this provider, pass `-var="manage_oidc_provider=false"` and `-var="existing_oidc_provider_arn=<existing-arn>"`.
- The scoped `github-deploy-role` (assumed from `refs/heads/main` and the `production` environment) and read-only `github-plan-role` (assumed from pull requests and `main`).
- The shared immutable ECR repository (`resolvedesk-api`) for container images.

Choose a globally unique state bucket name (3 to 63 lowercase characters, for example `resolvedesk-tf-state-<unique-suffix>`):

```powershell
$StateBucket = "resolvedesk-tf-state-<unique-suffix>"
$RepoRoot = (Get-Location).Path
```

### Option A: Using Docker (`hashicorp/terraform:1.16.5`)

Mount the repository and your local `~/.aws` directory into the container (if you use `aws sso login` or environment variables instead of static credentials, pass `-e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_REGION` after exporting temporary session credentials):

```powershell
docker run --rm -it `
  -v "${RepoRoot}:/workspace" `
  -v "${HOME}\.aws:/root/.aws:ro" `
  -e AWS_REGION="us-east-1" `
  -w /workspace/infra/bootstrap/oidc-and-state `
  hashicorp/terraform:1.16.5 init

docker run --rm -it `
  -v "${RepoRoot}:/workspace" `
  -v "${HOME}\.aws:/root/.aws:ro" `
  -e AWS_REGION="us-east-1" `
  -w /workspace/infra/bootstrap/oidc-and-state `
  hashicorp/terraform:1.16.5 apply -var="state_bucket_name=$StateBucket"
```

### Option B: Using Local Terraform (`1.16.5`)

```powershell
terraform -chdir="infra/bootstrap/oidc-and-state" init
terraform -chdir="infra/bootstrap/oidc-and-state" apply -var="state_bucket_name=$StateBucket"
```

### Record Bootstrap Outputs

Print and save these four outputs needed for GitHub Actions (you will pass them in Step 3):

```powershell
terraform -chdir="infra/bootstrap/oidc-and-state" output
```

(With Docker, replace `terraform -chdir=...` with the same `docker run` command ending in `output`.)

| Output | Example format | Used for |
|---|---|---|
| `state_bucket_name` | `resolvedesk-tf-state-<unique-suffix>` | `TF_STATE_BUCKET` |
| `ecr_repository_name` | `resolvedesk-api` | `ECR_REPOSITORY` |
| `deploy_role_arn` | `arn:aws:iam::<account-id>:role/github-deploy-role` | `AWS_DEPLOY_ROLE_ARN` |
| `plan_role_arn` | `arn:aws:iam::<account-id>:role/github-plan-role` | `AWS_PLAN_ROLE_ARN` |

Keep the generated local `infra/bootstrap/oidc-and-state/terraform.tfstate` file out of Git (it is ignored) and backed up securely, because you need it if you ever update or destroy the bootstrap stack.

## Step 2: Neon Free Postgres and SSM Parameter Store

1. Create a **Neon Free** project in **AWS US East (N. Virginia) `us-east-1`** so it sits in the same region as the Lambda functions.
2. Create separate databases or branches for `dev` and `prod` (recommended so dev tests cannot touch prod rows).
3. In the Neon SQL Editor for each database, enable `pgvector`:
   ```sql
   CREATE EXTENSION IF NOT EXISTS vector;
   ```
   (Migration `0002_policy_search_schema.py` also runs `CREATE EXTENSION IF NOT EXISTS vector;` on PostgreSQL, so running it beforehand confirms extension permissions early.)
4. Copy the pooled or direct PostgreSQL connection string from Neon and change the driver prefix to `postgresql+psycopg://` (the repository uses SQLAlchemy 2 with `psycopg[binary]`):
   ```text
   postgresql+psycopg://<user>:<password>@<neon-host>/<database>?sslmode=require
   ```
5. Prompt for the `dev` connection string without writing it to a file, run Alembic migrations, seed the deterministic synthetic bank fixtures, and store it in SSM Parameter Store (clear terminal scrollback afterwards or use `Read-Host -AsSecureString` and convert via `[System.Net.NetworkCredential]::new('', $sec).Password` if you share your screen):
   ```powershell
   $DevDbUrl = Read-Host "Paste DEV database URL (postgresql+psycopg://...)"
   $env:DATABASE_URL = $DevDbUrl

   uv sync --locked
   uv run alembic -c packages/bank/alembic.ini upgrade head
   uv run python -c "import os; from resolvedesk_bank import create_bank_engine, create_session_factory; from resolvedesk_bank.seed import seed_synthetic_bank; engine = create_bank_engine(os.environ['DATABASE_URL']); Session = create_session_factory(engine); s = Session(); print(seed_synthetic_bank(s)); s.close()"

   aws ssm put-parameter `
     --region us-east-1 `
     --name /resolvedesk/dev/database_url `
     --type SecureString `
     --overwrite `
     --value "$DevDbUrl"

   Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
   Remove-Variable DevDbUrl -ErrorAction SilentlyContinue
   ```
6. Repeat the same steps for `prod`, targeting `/resolvedesk/prod/database_url`:
   ```powershell
   $ProdDbUrl = Read-Host "Paste PROD database URL (postgresql+psycopg://...)"
   $env:DATABASE_URL = $ProdDbUrl

   uv run alembic -c packages/bank/alembic.ini upgrade head
   uv run python -c "import os; from resolvedesk_bank import create_bank_engine, create_session_factory; from resolvedesk_bank.seed import seed_synthetic_bank; engine = create_bank_engine(os.environ['DATABASE_URL']); Session = create_session_factory(engine); s = Session(); print(seed_synthetic_bank(s)); s.close()"

   aws ssm put-parameter `
     --region us-east-1 `
     --name /resolvedesk/prod/database_url `
     --type SecureString `
     --overwrite `
     --value "$ProdDbUrl"

   Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
   Remove-Variable ProdDbUrl -ErrorAction SilentlyContinue
   ```
7. Confirm both parameters exist without printing their values:
   ```powershell
   aws ssm describe-parameters `
     --region us-east-1 `
     --parameter-filters "Key=Name,Option=BeginsWith,Values=/resolvedesk/" `
     --query "Parameters[].[Name,Type,Version]" `
     --output table
   ```

The API Lambda reads `DATABASE_URL_PARAM_NAME` at startup via `ssm:GetParameter` with `WithDecryption=True`, so database credentials stay out of Lambda environment variables and Terraform state.

## Step 3: GitHub Repository Variables and `production` Environment

Pick four globally unique S3 bucket names that start with `resolvedesk-` (required by the scoped IAM policy on `github-deploy-role`), and set your alert email address.

```powershell
$Repo = "ahmedsh711/resolvedesk"

gh variable set AWS_REGION --repo $Repo --body "us-east-1"
gh variable set AWS_DEPLOY_ROLE_ARN --repo $Repo --body "arn:aws:iam::<account-id>:role/github-deploy-role"
gh variable set AWS_PLAN_ROLE_ARN --repo $Repo --body "arn:aws:iam::<account-id>:role/github-plan-role"
gh variable set TF_STATE_BUCKET --repo $Repo --body "resolvedesk-tf-state-<unique-suffix>"
gh variable set ECR_REPOSITORY --repo $Repo --body "resolvedesk-api"

gh variable set DEV_SITE_BUCKET_NAME --repo $Repo --body "resolvedesk-dev-site-<unique-suffix>"
gh variable set DEV_POLICY_BUCKET_NAME --repo $Repo --body "resolvedesk-dev-policies-<unique-suffix>"
gh variable set PROD_SITE_BUCKET_NAME --repo $Repo --body "resolvedesk-prod-site-<unique-suffix>"
gh variable set PROD_POLICY_BUCKET_NAME --repo $Repo --body "resolvedesk-prod-policies-<unique-suffix>"

gh variable set ALERT_EMAIL --repo $Repo --body "<you@example.com>"
```

Notes on optional variables:

- `DEV_INGESTION_IMAGE_URI` and `PROD_INGESTION_IMAGE_URI` are optional and default to the built API image digest produced by the `build` job. Set them only if you deploy a separate ingestion container image.
- Confirm the saved variable names and values (none of these are secrets):
  ```powershell
  gh variable list --repo $Repo
  ```

### Create the `production` GitHub Environment

`deploy-prod` uses `environment: production` so promotion to production can wait for manual approval:

1. Open `https://github.com/ahmedsh711/resolvedesk/settings/environments`.
2. Click **New environment**, name it `production`, and click **Configure environment**.
3. Enable **Required reviewers**, add your GitHub user account, and click **Save protection rules**.

## Step 4: First Deploy and Live Verification

1. Trigger the deploy workflow on `main`:
   ```powershell
   gh workflow run deploy.yml --ref main --repo ahmedsh711/resolvedesk
   ```
2. Watch the job chain in GitHub Actions:
   ```powershell
   gh run list --workflow=deploy.yml --limit 3 --repo ahmedsh711/resolvedesk
   gh run watch --repo ahmedsh711/resolvedesk
   ```
   The expected job order is `build` -> `deploy-dev` -> `short-eval` -> `deploy-prod`.
3. If you enabled Required reviewers on `production`, approve `deploy-prod` in the GitHub Actions run UI after `short-eval` passes (or leave it pending until you are ready to promote `prod`).
4. Fetch the deployed API Function URL and site URL from Terraform outputs or the GitHub Actions logs:
   ```powershell
   terraform -chdir="infra/envs/dev" init -reconfigure `
     -backend-config="bucket=$StateBucket" `
     -backend-config="key=dev/terraform.tfstate" `
     -backend-config="region=us-east-1" `
     -backend-config="use_lockfile=true"

   $DevApiUrl = terraform -chdir="infra/envs/dev" output -raw api_function_url
   $DevSiteUrl = terraform -chdir="infra/envs/dev" output -raw site_url
   Write-Host "Dev API: $DevApiUrl"
   Write-Host "Dev Site: $DevSiteUrl"
   ```
5. Run the live smoke test against the deployed Lambda Function URL:
   ```powershell
   uv run python scripts/smoke_live_api.py --base-url "$DevApiUrl"
   ```
   This verifies `GET /health` and `GET /ready`. Deployed Lambda sets `RESOLVEDESK_LOCAL_AUTH=0`, so `POST /v1/dev/token` returns `404`. To run `--check-sse` against deployed Lambda, pass a short-lived Cognito bearer token through `RESOLVEDESK_SMOKE_TOKEN` (not on the command line, so it stays out of shell history and process arguments), then remove the environment variable right away:
   ```powershell
   $env:RESOLVEDESK_SMOKE_TOKEN = Read-Host "Paste short-lived Cognito bearer token"
   uv run python scripts/smoke_live_api.py --base-url "$DevApiUrl" --check-sse
   Remove-Item Env:RESOLVEDESK_SMOKE_TOKEN -ErrorAction SilentlyContinue
   ```
   For local or `RESOLVEDESK_LOCAL_AUTH=1` instances, omit `RESOLVEDESK_SMOKE_TOKEN` so `--check-sse` requests `POST /v1/dev/token` and checks the `delta`, `confirmation_required`, and `done` SSE events:
   ```powershell
   uv run python scripts/smoke_live_api.py --base-url "http://127.0.0.1:8080" --check-sse
   ```
   Notes on components that still need follow-up configuration before live user traffic:
   - `infra/modules/login` provisions a Cognito User Pool and public OAuth `code`-flow app client (`generate_secret = false`, `openid`/`email`/`profile` scopes) for Cognito Hosted UI PKCE sign-in. Configure a Cognito domain and test user before signing in through the browser.
   - `infra/modules/ingestion` wires S3 upload notifications into SQS and maps the queue to the ingestion Lambda function, defaulting to the API container image. Supply a dedicated SQS policy ingestion Lambda handler before uploading policy documents to S3 for automatic indexing.
6. Confirm SNS and AWS Budget alert emails:
   - Open the inbox for `ALERT_EMAIL` and click **Confirm subscription** on the SNS confirmation email(s) from `resolvedesk-dev-alerts` (and `resolvedesk-prod-alerts` if deployed).
   - Confirm in AWS Budgets (or with `aws budgets describe-budgets --account-id <account-id>`) that all three monthly budgets (`$5`, `$20`, `$40`) exist with `include_credit = false` in `us-east-1`, and that the `$40` budget also alerts at `80%` forecasted spend.
7. Run a timed rollback drill using [rollback.md](rollback.md) and fill in its **Drill Timing Checklist** with the real UTC start time, end time, elapsed duration, and image digests.

## Step 5: Teardown (`terraform destroy`)

Only destroy cloud resources after confirming with the project owner and backing up any data you want to keep.

1. Empty the S3 buckets in the environment you are destroying. `dev` buckets use `force_destroy = true`, while `prod` buckets use `force_destroy = false` and must be emptied (including object versions and delete markers) before `terraform destroy` will succeed.
2. Destroy `prod` (if deployed) and `dev`:
   ```powershell
   foreach ($EnvName in @("prod", "dev")) {
     terraform -chdir="infra/envs/$EnvName" init -reconfigure `
       -backend-config="bucket=$StateBucket" `
       -backend-config="key=$EnvName/terraform.tfstate" `
       -backend-config="region=us-east-1" `
       -backend-config="use_lockfile=true"

     terraform -chdir="infra/envs/$EnvName" destroy `
       -var="site_bucket_name=resolvedesk-$EnvName-site-<unique-suffix>" `
       -var="policy_bucket_name=resolvedesk-$EnvName-policies-<unique-suffix>" `
       -var="api_image_uri=<account-id>.dkr.ecr.us-east-1.amazonaws.com/resolvedesk-api@sha256:<64-hex>" `
       -var="ingestion_image_uri=<account-id>.dkr.ecr.us-east-1.amazonaws.com/resolvedesk-api@sha256:<64-hex>"
   }
   ```
   (Skip `prod` if you never deployed it.)
3. Delete the SSM parameters if you no longer need them:
   ```powershell
   aws ssm delete-parameter --region us-east-1 --name /resolvedesk/dev/database_url
   aws ssm delete-parameter --region us-east-1 --name /resolvedesk/prod/database_url
   ```
4. Delete the Neon project from the Neon Console (or keep it on the Free tier if paused).
5. Destroy the bootstrap stack last. First empty the versioned S3 state bucket and remove any remaining images from `resolvedesk-api` if Terraform reports the bucket or repository is not empty:
   ```powershell
   terraform -chdir="infra/bootstrap/oidc-and-state" destroy `
     -var="state_bucket_name=$StateBucket"
   ```
6. Open AWS Billing / Cost Explorer a day later and confirm ongoing daily charges return to `$0.00`.
