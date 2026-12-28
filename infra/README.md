# ResolveDesk Infrastructure (Terraform)

This directory defines the AWS infrastructure for ResolveDesk using Terraform `>= 1.16, < 2.0` and the `hashicorp/aws` provider `>= 6.0, < 7.0`.

No `terraform apply` runs without explicit approval. Only local formatting and validation run during development; GitHub Actions applies approved changes through OIDC.

## Layout

| Path | Purpose |
|---|---|
| `bootstrap/oidc-and-state/` | Private S3 state bucket (native S3 locking via `use_lockfile = true`), GitHub Actions OIDC provider, `github-deploy-role`, and read-only `github-plan-role`. |
| `modules/site/` | Private S3 bucket for `apps/web/out/`, CloudFront OAC (`sigv4`), CloudFront Function rewriting extensionless and trailing-slash routes to `index.html`, HTTPS redirect, and security headers. |
| `modules/api/` | Immutable ECR repository, 14-day CloudWatch log group, least-privilege IAM role (SSM parameter reads under `/resolvedesk/<env>/*`, optional Bedrock toggle), and Lambda Function URL with `RESPONSE_STREAM`. |
| `modules/ingestion/` | Private policy documents S3 bucket, SQS queue and DLQ (`maxReceiveCount = 3`), S3 object-created notification, least-privilege ingestion Lambda, and event source mapping (`batch_size = 1`). |
| `modules/login/` | Cognito User Pool (email sign-in, `custom:customer_id`), public PKCE SPA client (`code` flow, no secret), and `customer`, `staff`, and `manager` groups. |
| `modules/alarms/` | SNS alerts topic, three monthly AWS Budgets at `$5`, `$20`, and `$40` USD with `include_credit = false`, and four CloudWatch alarms (API error rate, API p95 duration, SQS queue age, estimated monthly charges). |
| `envs/dev/` | Development environment root wiring all five modules (`force_destroy = true` on non-state buckets, `mfa_configuration = "OFF"` by default). |
| `envs/prod/` | Production environment root wiring all five modules (`force_destroy = false`, `mfa_configuration = "OPTIONAL"`, no localhost origins). |

## Design Notes

- **No VPC on the API Lambda:** Lambda Function URLs cannot stream responses inside a VPC, and staying outside a VPC avoids the recurring NAT Gateway cost.
- **No secrets in Terraform:** Only SSM Parameter Store names (for example `/resolvedesk/dev/database_url`) are passed in Lambda environment variables. Actual values live in SSM outside Git.
- **Native S3 state locking:** Terraform `1.10+` supports `use_lockfile = true` on the S3 backend, so no DynamoDB lock table is needed.
- **Budget alerts exclude credits:** The `$5`, `$20`, and `$40` budgets set `include_credit = false` so alerts trigger on real usage even while AWS promotional credits remain. The `$40` budget also warns at 80% forecasted spend.
- **Billing metric region:** AWS publishes `AWS/Billing` `EstimatedCharges` metrics only in `us-east-1` after billing alerts are turned on in the AWS Billing console.
- **Immutable images:** Both `dev` and `prod` expect ECR image URIs pinned by `@sha256:` digest. Build the image once, test it in `dev`, and promote the same digest to `prod`.
- **OIDC trust:** `github-deploy-role` only accepts tokens for `repo:ahmedsh711/resolvedesk:ref:refs/heads/main` and `repo:ahmedsh711/resolvedesk:environment:production`. `github-plan-role` only accepts `pull_request` and `refs/heads/main`.

## Bootstrap Steps (after explicit approval)

1. Turn on MFA for the AWS account root user and enable billing alerts in the Billing console (`us-east-1`).
2. Create the state bucket and OIDC roles from `infra/bootstrap/oidc-and-state/` once, then store the resulting bucket name and role ARNs in GitHub repository/environment variables. Make sure `vars.ECR_REPOSITORY` starts with `resolvedesk-` so it matches the scoped ECR permissions in `github-deploy-role`.
3. Put `DATABASE_URL` in SSM Parameter Store at `/resolvedesk/dev/database_url` (and `/resolvedesk/prod/database_url` before deploying `prod`). Note: Terraform passes `DATABASE_URL_PARAM_NAME` (not plaintext credentials); wire runtime SSM resolution in `apps/api/src/resolvedesk_api/server.py` (which currently reads `DATABASE_URL` directly) before live AWS deployment.
4. Pass backend settings at `init` time with `-backend-config` so no bucket names are hardcoded (use `key=dev/terraform.tfstate` for dev and `key=prod/terraform.tfstate` for prod to match `.github/workflows/deploy.yml`):

```sh
terraform init \
  -backend-config="bucket=<state-bucket-name>" \
  -backend-config="key=dev/terraform.tfstate" \
  -backend-config="region=us-east-1"
```

## Local Validation

Format and validate locally using the Docker image (zero AWS credentials required):

```powershell
docker run --rm -v "${PWD}/infra:/infra" -w /infra hashicorp/terraform:1.16.5 fmt -check -recursive

foreach ($dir in @("bootstrap/oidc-and-state", "envs/dev", "envs/prod")) {
  docker run --rm -v "${PWD}/infra:/infra" -w "/infra/$dir" hashicorp/terraform:1.16.5 init -backend=false
  docker run --rm -v "${PWD}/infra:/infra" -w "/infra/$dir" hashicorp/terraform:1.16.5 validate
}
```

Remove the generated `.terraform/` directories (and `.terraform.lock.hcl` if not intentionally committing provider lockfiles) before committing.
