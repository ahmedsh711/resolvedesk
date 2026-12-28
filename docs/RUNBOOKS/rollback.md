# ResolveDesk Rollback Runbook

This runbook covers rolling back the ResolveDesk API Lambda, the static website, and database migrations after a bad deploy.

## When to Roll Back

Roll back immediately if any of these happen after a deploy:

- A CloudWatch alarm fires for elevated 5xx errors, throttling, or latency.
- `scripts/smoke_live_api.py` fails against the deployed Function URL.
- The action gate audit shows unexpected unauthorized writes, cross-customer attempts, or a spike in blocked valid actions.
- Customers cannot sign in, load chat history, or complete a confirmation.

Stop ongoing deploys while rolling back so a new pipeline run does not overwrite your fix.

## Drill Timing Checklist

Record timestamps during every real rollback or timed rollback drill. Leave live timings blank until measured.

| Field | Value |
|---|---|
| Environment (`dev` / `prod`) | |
| Operator | |
| Start time (UTC) | |
| Service restored time (UTC) | |
| Elapsed duration | not measured |
| Previous commit / ECR digest | |
| Bad commit / ECR digest | |
| Verification passed (`yes` / `no`) | |
| Terraform state synced (`yes` / `no`) | |

Checklist:

1. Record the UTC start time and the failing symptom (alarm name, trace ID, or smoke error).
2. Confirm the last known good ECR digest or Git commit from GitHub Actions run history.
3. Run the matching rollback option below.
4. Run all verification steps and record the UTC end time.
5. Update Terraform/Git if you used an emergency CLI override.

## Option A: API Lambda Rollback

Prefer pinning the previous immutable ECR digest (`sha256:...`) through Terraform. Never roll back by rebuilding a mutable tag like `latest`.

### Standard Rollback (Terraform)

1. Find the previous known good `api_image_uri` (`<account>.dkr.ecr.<region>.amazonaws.com/<repo>@sha256:<64-hex>`) from the prior green `Deploy` workflow run output (`build.outputs.image_uri`), or list recent images in ECR:

   ```bash
   aws ecr describe-images \
     --repository-name "${ECR_REPOSITORY}" \
     --query 'reverse(sort_by(imageDetails,&imagePushedAt))[0:5].[imagePushedAt,imageTags,imageDigest]' \
     --output table
   ```

2. Initialize Terraform for the affected environment (`dev` or `prod`):

   ```bash
   terraform -chdir="infra/envs/${ENV_NAME}" init -reconfigure \
     -backend-config="bucket=${TF_STATE_BUCKET}" \
     -backend-config="key=${ENV_NAME}/terraform.tfstate" \
     -backend-config="region=${AWS_REGION}" \
     -backend-config="use_lockfile=true"
   ```

3. Apply with the previous immutable image URI:

   ```bash
   terraform -chdir="infra/envs/${ENV_NAME}" apply \
     -var="api_image_uri=${PREVIOUS_IMAGE_URI}"
   ```

4. Check that the Lambda function is active on the expected digest:

   ```bash
   aws lambda get-function-configuration \
     --function-name "${LAMBDA_FUNCTION_NAME}" \
     --query '[LastUpdateStatus,CodeSha256]' \
     --output table
   ```

### Emergency Rollback (AWS CLI, then Terraform Sync)

If Terraform state is locked or slow during an outage, update the Lambda image directly first:

```bash
aws lambda update-function-code \
  --function-name "${LAMBDA_FUNCTION_NAME}" \
  --image-uri "${PREVIOUS_IMAGE_URI}"

aws lambda wait function-updated \
  --function-name "${LAMBDA_FUNCTION_NAME}"
```

As soon as service is stable, run the standard `terraform apply -var="api_image_uri=${PREVIOUS_IMAGE_URI}"` command above so Terraform state matches the live function before the next CI deploy.

## Option B: Static Website Rollback

`apps/web/out/` is built with `NEXT_PUBLIC_LOCAL_AUTH=0` and the environment's `NEXT_PUBLIC_API_BASE_URL` baked in at build time. Always rebuild or restore files for the matching environment.

### Rebuild From a Previous Commit

1. Check out the previous good commit in a clean temporary worktree:

   ```bash
   git worktree add ../resolvedesk-rollback "${PREVIOUS_COMMIT_SHA}"
   ```

2. Build with production settings and the exact API URL for that environment:

   ```bash
   NEXT_PUBLIC_LOCAL_AUTH=0 \
   NEXT_PUBLIC_API_BASE_URL="${API_BASE_URL}" \
   npm --prefix ../resolvedesk-rollback/apps/web ci

   NEXT_PUBLIC_LOCAL_AUTH=0 \
   NEXT_PUBLIC_API_BASE_URL="${API_BASE_URL}" \
   npm --prefix ../resolvedesk-rollback/apps/web run build
   ```

3. Sync to the environment S3 bucket and invalidate CloudFront:

   ```bash
   aws s3 sync ../resolvedesk-rollback/apps/web/out "s3://${SITE_BUCKET}" --delete
   INVALIDATION_ID="$(aws cloudfront create-invalidation \
     --distribution-id "${CLOUDFRONT_DISTRIBUTION_ID}" \
     --paths "/*" \
     --query 'Invalidation.Id' \
     --output text)"
   ```

4. Wait for the invalidation to complete and remove the temporary worktree:

   ```bash
   aws cloudfront wait invalidation-completed \
     --distribution-id "${CLOUDFRONT_DISTRIBUTION_ID}" \
     --id "${INVALIDATION_ID}"
   git worktree remove ../resolvedesk-rollback
   ```

### Restore From S3 Versioning

If bucket versioning is enabled on `s3://${SITE_BUCKET}`, roll back by handling each object category:

1. Copy prior object versions back to the current key for files overwritten by the bad deploy.
2. Remove delete markers for files deleted by the bad deploy.
3. Delete newly added files that only existed in the bad deploy.
4. Run `aws cloudfront create-invalidation --distribution-id "${CLOUDFRONT_DISTRIBUTION_ID}" --paths "/*"` and confirm the restored site points at the right `API_BASE_URL`.

## Option C: Database Migration Rollback Safety Rules

- Do not run destructive `alembic downgrade` commands automatically in CI or on live data. Dropping columns or tables deletes audit, confirmation, or handover records.
- Take a database snapshot or branch before any manual schema rollback.
- Prefer forward fixes (expand-and-contract): ship a new migration that restores compatibility or backfills data without deleting existing rows.
- Check the current revision before making any decision:

  ```bash
  uv run alembic -c packages/bank/alembic.ini current
  uv run alembic -c packages/bank/alembic.ini history
  ```

- If a migration has not been applied to live customer data and is verified reversible in `dev` first, test the downgrade on a fresh copy of the database before touching `prod`.

## Verification After Rollback

1. Run the live smoke test against the restored API URL:

   ```bash
   uv run python scripts/smoke_live_api.py --base-url "${API_BASE_URL}"
   ```

2. Check CloudWatch Logs and metrics for the API Lambda over the next 15 minutes to confirm 5xx errors and p95 latency returned to normal.
3. Open the web app, sign in, and confirm a test conversation loads without console errors.
4. Check `/v1/audit` (or the `/audit` view) for any trace IDs collected during the incident and verify no unauthorized or cross-customer writes occurred.
5. Record the rollback outcome, root cause, start/end timestamps, and follow-up fix PR.
