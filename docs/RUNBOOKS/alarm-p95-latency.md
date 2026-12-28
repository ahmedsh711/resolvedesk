# ResolveDesk API p95 Latency Alarm Runbook

This runbook covers triage and recovery when the API Lambda p95 duration alarm fires.

## Alarm Details

| Setting | Value |
|---|---|
| Terraform resource | `aws_cloudwatch_metric_alarm.api_p95_latency` (`infra/modules/alarms/main.tf`) |
| Alarm name | `${var.name_prefix}-api-p95-latency` (for example `resolvedesk-dev-api-p95-latency` or `resolvedesk-prod-api-p95-latency`) |
| Namespace | `AWS/Lambda` |
| Metric name | `Duration` |
| Statistic | `p95` (`extended_statistic = "p95"`) |
| Dimension | `FunctionName = <FUNCTION_NAME>` (`${var.name_prefix}-api`) |
| Period | `300` seconds (5 minutes) |
| Threshold | `10000` ms (10 seconds, default of `var.api_p95_latency_threshold_ms` in `infra/modules/alarms/variables.tf`) |
| Comparison operator | `GreaterThanThreshold` |
| Evaluation periods | `2` consecutive 5-minute periods (10 minutes total) |
| Missing data behavior | `notBreaching` |
| Actions | `alarm_actions` and `ok_actions` publish to SNS topic `${var.name_prefix}-alerts` |

Note: The API Lambda uses `invoke_mode = "RESPONSE_STREAM"` with default `timeout = 60` seconds and `memory_size = 512` MB (`infra/modules/api/main.tf`, `infra/modules/api/variables.tf`). `Duration` measures total execution time until the full response stream completes.

## Customer Impact

- At least 5% of API invocations take longer than 10 seconds to finish.
- Chat replies feel sluggish or stall mid-stream, and clients may time out or retry requests.
- Duplicate user retries can trigger rate limiting (`429 rate_limit_exceeded`) or extra model spend.
- If latency climbs toward the 60-second Lambda timeout, requests turn into unhandled errors and trigger `api_error_rate`.

## First 5 Minutes

All commands below are read-only. Set the target values first:

```bash
AWS_REGION="<AWS_REGION>"
ENV="<ENV>" # dev or prod
FUNCTION_NAME="resolvedesk-${ENV}-api"
ALARM_NAME="resolvedesk-${ENV}-api-p95-latency"
```

1. Confirm alarm state and recent threshold history:

   ```bash
   aws cloudwatch describe-alarms \
     --region "${AWS_REGION}" \
     --alarm-names "${ALARM_NAME}" \
     --query 'MetricAlarms[0].[AlarmName,StateValue,StateUpdatedTimestamp,StateReason]' \
     --output table
   ```

2. Pull `Duration` (`p95`, `p50`, `Maximum`) and `Invocations` (`Sum`) for the last hour:

   ```bash
   START_TIME="$(date -u -d '60 minutes ago' +%Y-%m-%dT%H:%M:%SZ)"
   END_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

   aws cloudwatch get-metric-statistics \
     --region "${AWS_REGION}" \
     --namespace AWS/Lambda \
     --metric-name Duration \
     --dimensions Name=FunctionName,Value="${FUNCTION_NAME}" \
     --start-time "${START_TIME}" \
     --end-time "${END_TIME}" \
     --period 300 \
     --extended-statistics p50 p95 \
     --statistics Maximum \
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
   ```

3. Pull Lambda `REPORT` lines from CloudWatch Logs to separate cold starts (`Init Duration`) from warm execution time (`Duration`):

   ```bash
   aws logs filter-log-events \
     --region "${AWS_REGION}" \
     --log-group-name "/aws/lambda/${FUNCTION_NAME}" \
     --start-time "$(( $(date -u +%s) * 1000 - 1800000 ))" \
     --filter-pattern "REPORT RequestId" \
     --limit 50 \
     --query 'events[].[timestamp,message]' \
     --output text
   ```

4. Check current Lambda memory size, timeout, and recent config updates:

   ```bash
   aws lambda get-function-configuration \
     --region "${AWS_REGION}" \
     --function-name "${FUNCTION_NAME}" \
     --query '[LastUpdateStatus,LastModified,MemorySize,Timeout,Environment.Variables.RESOLVEDESK_MODEL_MODE]' \
     --output table
   ```

5. Check whether the live API responds quickly on a lightweight call:

   ```bash
   uv run python scripts/smoke_live_api.py --base-url "<API_BASE_URL>"
   ```

## Common Root Causes

- **Cold starts on low traffic:** Container image startup (`Init Duration`) adds seconds to the first request in a window. With low traffic, one cold start can push `p95` above `10000` ms.
- **Slow model provider responses:** External LLM latency spikes or retry backoffs when `RESOLVEDESK_MODEL_MODE` is `gemini` or `openrouter`.
- **Database slowdown or lock contention:** Unindexed policy search queries, checkpoint table growth, or Postgres cold wake-up (for example serverless Postgres resuming from idle).
- **Large prompt or multi-step tool loop:** A conversation carrying long history or multiple sequential tool calls increases total streamed response time.
- **Undersized Lambda memory/CPU:** Default `512` MB gives limited CPU share; heavy imports or embedding/JSON work run slower when CPU-bound.
- **Recent deploy regression:** A new image increased dependency startup time, added synchronous blocking work, or removed a database index.

## Immediate Mitigation

1. **Correlates with a deploy:** Roll back the API Lambda to the previous immutable ECR digest (see Rollback below).
2. **Mostly cold starts (`Init Duration` makes up most of `Duration`):** Compare `p50` vs `p95` and total `Invocations`. Keep `vpc_config` unset (adding a VPC breaks Function URL streaming and adds latency/NAT cost). Do not enable Provisioned Concurrency without cost approval because of the tight AWS budget.
3. **Database query latency:** Check Postgres CPU, active connections, and slow query logs. Confirm recent migrations applied expected indexes.
4. **Model provider slowdown:** Check the upstream provider status page and verify request retry counts in CloudWatch Logs.
5. **Confirmed CPU-bound warm latency:** Measure in `dev` first before proposing a `memory_size` change in `infra/modules/api/variables.tf` (via PR/Terraform, not ad hoc console edits).

## Rollback

If latency increased right after a release, follow **Option A: API Lambda Rollback** in [docs/RUNBOOKS/rollback.md](rollback.md) to pin `${FUNCTION_NAME}` back to the previous immutable `@sha256:` image digest.

After rollback, confirm `p95` `Duration` drops below `10000` ms for two consecutive 5-minute evaluation periods and the alarm returns to `OK`.

## Post-Incident Follow-Up

1. Record `p50`, `p95`, `Maximum`, and `Init Duration` values from before, during, and after the incident.
2. Note whether the slowness came from cold start, database, model provider, or application code.
3. If cold start caused the breach during a low-traffic period, review container image size and lazy imports before adjusting the alarm threshold.
4. Keep `RESPONSE_STREAM` enabled and `vpc_config` absent in `infra/modules/api/main.tf` (covered by `tests/test_deploy_config.py`).
5. File a tracked fix for any slow query, missing index, or retry loop uncovered during triage.
