# ResolveDesk API Error Rate Alarm Runbook

This runbook covers triage and recovery when the API Lambda error rate alarm fires.

## Alarm Details

| Setting | Value |
|---|---|
| Terraform resource | `aws_cloudwatch_metric_alarm.api_error_rate` (`infra/modules/alarms/main.tf`) |
| Alarm name | `${var.name_prefix}-api-error-rate` (for example `resolvedesk-dev-api-error-rate` or `resolvedesk-prod-api-error-rate`) |
| Metric math expression (`error_rate`) | `IF(invocations > 0, (errors / invocations) * 100, 0)` |
| Underlying metrics | `errors`: `AWS/Lambda` `Errors` (`Sum`, period `300` seconds); `invocations`: `AWS/Lambda` `Invocations` (`Sum`, period `300` seconds) |
| Dimension | `FunctionName = <FUNCTION_NAME>` (`${var.name_prefix}-api`) |
| Threshold | `5`% (default of `var.api_error_rate_threshold_percent`) |
| Comparison operator | `GreaterThanThreshold` |
| Evaluation periods | `2` consecutive 5-minute periods (10 minutes total) |
| Missing data behavior | `notBreaching` |
| Actions | `alarm_actions` and `ok_actions` publish to SNS topic `${var.name_prefix}-alerts` |

Note: Lambda `Errors` counts unhandled invocation errors, timeouts, and out-of-memory crashes. It does not count handled HTTP 4xx responses returned by FastAPI (for example auth failures or rate limits).

## Customer Impact

- Customers receive HTTP 500 or 502 responses from the API Function URL when sending chat messages, signing in, loading conversations, or confirming bank actions.
- Pending confirmations and bank writes may fail before completion. Check the audit log before asking customers to retry a write manually.
- Low traffic amplifies this metric: 1 failed call out of 10 invocations produces a 10% error rate and can breach the alarm.

## First 5 Minutes

All commands below are read-only. Set the target values first:

```bash
AWS_REGION="<AWS_REGION>"
ENV="<ENV>" # dev or prod
FUNCTION_NAME="resolvedesk-${ENV}-api"
ALARM_NAME="resolvedesk-${ENV}-api-error-rate"
```

1. Confirm alarm state, reason, and last state transition:

   ```bash
   aws cloudwatch describe-alarms \
     --region "${AWS_REGION}" \
     --alarm-names "${ALARM_NAME}" \
     --query 'MetricAlarms[0].[AlarmName,StateValue,StateUpdatedTimestamp,StateReason]' \
     --output table
   ```

2. Pull `Errors`, `Invocations`, and `Throttles` for the last hour at 5-minute resolution to see volume versus spike:

   ```bash
   START_TIME="$(date -u -d '60 minutes ago' +%Y-%m-%dT%H:%M:%SZ)"
   END_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

   aws cloudwatch get-metric-statistics \
     --region "${AWS_REGION}" \
     --namespace AWS/Lambda \
     --metric-name Errors \
     --dimensions Name=FunctionName,Value="${FUNCTION_NAME}" \
     --start-time "${START_TIME}" \
     --end-time "${END_TIME}" \
     --period 300 \
     --statistics Sum \
     --output table

   aws cloudwatch get-metric-statistics \
     --region "${AWS_REGION}" \
     --namespace AWS/Lambda \
     --metric-name Invocations \
     --dimensions Name=FunctionName,Value="${FUNCTION_NAME}" \
     --start-time "${START_TIME}" \
     --end-time "${END_TIME}" \
     --period 300 \
     --statistics Sum \
     --output table

   aws cloudwatch get-metric-statistics \
     --region "${AWS_REGION}" \
     --namespace AWS/Lambda \
     --metric-name Throttles \
     --dimensions Name=FunctionName,Value="${FUNCTION_NAME}" \
     --start-time "${START_TIME}" \
     --end-time "${END_TIME}" \
     --period 300 \
     --statistics Sum \
     --output table
   ```

3. Filter recent CloudWatch Logs for tracebacks, timeouts, out-of-memory errors, and database or SSM failures:

   ```bash
   aws logs filter-log-events \
     --region "${AWS_REGION}" \
     --log-group-name "/aws/lambda/${FUNCTION_NAME}" \
     --start-time "$(( $(date -u +%s) * 1000 - 1800000 ))" \
     --filter-pattern '?ERROR ?Traceback ?"Task timed out" ?"Runtime exited" ?Exception' \
     --limit 50 \
     --query 'events[].[timestamp,message]' \
     --output text
   ```

4. Check the currently deployed Lambda image digest, memory, timeout, and last update status:

   ```bash
   aws lambda get-function-configuration \
     --region "${AWS_REGION}" \
     --function-name "${FUNCTION_NAME}" \
     --query '[LastUpdateStatus,LastModified,MemorySize,Timeout,CodeSha256]' \
     --output table
   ```

5. Run the read-only live API smoke check against `<API_BASE_URL>` to verify whether the failure reproduces right now:

   ```bash
   uv run python scripts/smoke_live_api.py --base-url "<API_BASE_URL>"
   ```

## Common Root Causes

- **Bad API deploy:** An import error, schema mismatch, or missing environment variable introduced in the latest container image. Compare `LastModified` with recent GitHub Actions deploys.
- **Database outage or connection failure:** Postgres is unreachable, paused, out of connections, or `DATABASE_URL_PARAM_NAME` points to a missing or stale SSM parameter.
- **Model provider failure:** Upstream timeout, quota exhaustion, or invalid key when `RESOLVEDESK_MODEL_MODE` is `gemini` or `openrouter`.
- **Bedrock IAM or throttling error:** If `enable_bedrock` is true, check for `AccessDeniedException` or `ThrottlingException` in logs.
- **Lambda timeout or OOM:** Slow database queries or oversized responses hitting the 60-second default timeout or 512 MB default memory limit (`infra/modules/api/variables.tf`).
- **Low-volume test noise:** A single failed invocation during a smoke test or manual probe when total invocations are low.

## Immediate Mitigation

1. **Recent deploy matches the error start time:** Stop ongoing deploys and roll back the API Lambda to the previous immutable ECR digest. See the Rollback section below.
2. **Database connectivity error:** Check Postgres status and verify the SSM parameter name in `DATABASE_URL_PARAM_NAME` exists without printing its secret value:

   ```bash
   aws ssm describe-parameters \
     --region "${AWS_REGION}" \
     --parameter-filters "Key=Name,Option=BeginsWith,Values=/resolvedesk/${ENV}/" \
     --query 'Parameters[].[Name,LastModifiedDate,Version]' \
     --output table
   ```

3. **External model provider outage:** Confirm the provider status page. If the provider is down and you need chat up for demo use, switch `model_mode` via Terraform only with approval; otherwise leave fail-fast errors visible so the agent does not return fake replies.
4. **Timeout or OOM on normal traffic:** Check which endpoint timed out in CloudWatch Logs. Fix the slow query or payload first before raising `memory_size` or `timeout` in Terraform.
5. **Confirm audit integrity:** After errors stop, inspect `/v1/audit` (or the `/audit` UI view) for trace IDs logged during the outage to confirm no partial or cross-customer writes succeeded.

## Rollback

Follow **Option A: API Lambda Rollback** in [docs/RUNBOOKS/rollback.md](rollback.md) to revert `${FUNCTION_NAME}` to the previous known good immutable `@sha256:` image digest. If the error began after a frontend or schema change, check Option B and Option C in the same runbook.

After rollback, wait for two clean 5-minute evaluation periods (10 minutes) and verify the alarm returns to `OK`.

## Post-Incident Follow-Up

1. Record the UTC start time, restore time, root cause, affected trace IDs, and bad versus restored ECR digests.
2. Add a regression test reproducing the exact failure mode before merging a forward fix.
3. Review whether `scripts/smoke_live_api.py` caught the failure and extend it if the broken path was not exercised.
4. If you applied an emergency AWS CLI override, sync Terraform state to match the live Lambda configuration before the next CI deploy.
5. Check whether the alarm threshold or evaluation window needs adjustment only after collecting real traffic data; do not raise thresholds to silence real bugs.
