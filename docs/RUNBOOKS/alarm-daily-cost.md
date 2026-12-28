# ResolveDesk Cost and Budget Alarm Runbook

This runbook covers triage and response when the estimated AWS charges alarm or one of the monthly AWS Budgets notifications fires.

## Alarm Details

| Setting | Value |
|---|---|
| Terraform resource | `aws_cloudwatch_metric_alarm.estimated_charges` (`infra/modules/alarms/main.tf`) |
| Alarm name | `${var.name_prefix}-estimated-charges` (for example `resolvedesk-dev-estimated-charges` or `resolvedesk-prod-estimated-charges`) |
| Namespace | `AWS/Billing` |
| Metric name | `EstimatedCharges` |
| Statistic | `Maximum` |
| Dimension | `Currency = USD` |
| Region | `us-east-1` only (AWS publishes `AWS/Billing` metrics only in `us-east-1` after billing alerts are enabled in the Billing console) |
| Period | `21600` seconds (6 hours) |
| Threshold | `5` USD (default of `var.estimated_charges_threshold_usd` in `infra/modules/alarms/variables.tf`) |
| Comparison operator | `GreaterThanOrEqualToThreshold` |
| Evaluation periods | `1` period (6 hours) |
| Missing data behavior | `notBreaching` |
| Actions | `alarm_actions` publishes to SNS topic `${var.name_prefix}-alerts` (`ok_actions` is not configured on this alarm) |

Monthly AWS Budgets (`aws_budgets_budget.monthly` in `infra/modules/alarms/main.tf`):

- Three `COST` / `MONTHLY` budgets named `${var.name_prefix}-monthly-5usd` (`$5`), `${var.name_prefix}-monthly-20usd` (`$20`), and `${var.name_prefix}-monthly-40usd` (`$40`).
- All three set `include_credit = false` and `include_refund = false` so alerts reflect real spend even while promotional AWS credits remain.
- All three notify SNS topic `${var.name_prefix}-alerts` at `100%` `ACTUAL` spend (`GREATER_THAN`).
- The `$40` budget also notifies at `80%` `FORECASTED` spend (`$32` projected).

Application-level daily spend caps (`infra/modules/api/main.tf` and `infra/modules/api/variables.tf`):

- `RESOLVEDESK_MAX_DAILY_REQUESTS` (default `500` requests/day).
- `RESOLVEDESK_MAX_DAILY_SPEND_MICROUSD` (default `1000000` micro-USD, or `$1.00`/day).

## Customer Impact

- A billing alarm or budget notification does not stop live traffic by itself.
- If the API reaches `RESOLVEDESK_MAX_DAILY_REQUESTS` or `RESOLVEDESK_MAX_DAILY_SPEND_MICROUSD`, new chat requests are rejected with a cap error until the next UTC day.
- Unchecked runaway costs can exhaust the account credit balance (~$47 total budget per project guidance) and cause unexpected charges or service suspension.

## First 5 Minutes

All commands below are read-only. Remember that `AWS/Billing` metrics live in `us-east-1` regardless of where the API is deployed.

```bash
ENV="<ENV>" # dev or prod
ACCOUNT_ID="<ACCOUNT_ID>" # e.g. 123456789012
ALARM_NAME="resolvedesk-${ENV}-estimated-charges"
```

1. Confirm alarm state in `us-east-1`:

   ```bash
   aws cloudwatch describe-alarms \
     --region us-east-1 \
     --alarm-names "${ALARM_NAME}" \
     --query 'MetricAlarms[0].[AlarmName,StateValue,StateUpdatedTimestamp,StateReason]' \
     --output table
   ```

2. Read the last 7 days of `EstimatedCharges` (USD) in `us-east-1`:

   ```bash
   START_TIME="$(date -u -d '7 days ago' +%Y-%m-%dT%H:%M:%SZ)"
   END_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

   aws cloudwatch get-metric-statistics \
     --region us-east-1 \
     --namespace AWS/Billing \
     --metric-name EstimatedCharges \
     --dimensions Name=Currency,Value=USD \
     --start-time "${START_TIME}" \
     --end-time "${END_TIME}" \
     --period 21600 \
     --statistics Maximum \
     --output table
   ```

3. Check current actual and forecasted monthly spend across the `$5`, `$20`, and `$40` budgets:

   ```bash
   aws budgets describe-budgets \
     --account-id "${ACCOUNT_ID}" \
     --query 'Budgets[].[BudgetName,BudgetLimit.Amount,CalculatedSpend.ActualSpend.Amount,CalculatedSpend.ForecastedSpend.Amount]' \
     --output table
   ```

4. Break down month-to-date unblended cost by AWS service using Cost Explorer (note: Cost Explorer API calls carry a small per-request fee, so run sparingly):

   ```bash
   MONTH_START="$(date -u +%Y-%m-01)"
   TOMORROW="$(date -u -d 'tomorrow' +%Y-%m-%d)"

   aws ce get-cost-and-usage \
     --time-period "Start=${MONTH_START},End=${TOMORROW}" \
     --granularity MONTHLY \
     --metrics UnblendedCost \
     --group-by Type=DIMENSION,Key=SERVICE \
     --query 'ResultsByTime[0].Groups[].[Keys[0],Metrics.UnblendedCost.Amount]' \
     --output table
   ```

5. Check API Lambda and ingestion Lambda invocation counts in `<AWS_REGION>` over the last 24 hours to spot traffic spikes or retry loops:

   ```bash
   AWS_REGION="<AWS_REGION>"
   START_24H="$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)"
   END_NOW="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

   for FN in "resolvedesk-${ENV}-api" "resolvedesk-${ENV}-ingestion"; do
     echo "=== ${FN} ==="
     aws cloudwatch get-metric-statistics \
       --region "${AWS_REGION}" \
       --namespace AWS/Lambda \
       --metric-name Invocations \
       --dimensions Name=FunctionName,Value="${FN}" \
       --start-time "${START_24H}" \
       --end-time "${END_NOW}" \
       --period 3600 \
       --statistics Sum \
       --output table
   done
   ```

## Common Root Causes

- **Unplanned high-cost AWS resource:** Someone added a VPC / NAT Gateway, RDS instance, Provisioned Concurrency, or extra EC2/ECS task. The API Lambda intentionally stays outside a VPC to avoid NAT Gateway charges (`infra/modules/api/main.tf`).
- **Model or Bedrock spend spike:** Heavy eval runs, abuse against the public Function URL, or a retry loop pushing LLM usage up.
- **Ingestion retry loop:** A poison-pill policy file or repeated S3 upload loop generating continuous Lambda and SQS requests.
- **CloudWatch Logs or ECR storage creep:** Verbose logging or disabled ECR lifecycle policy (normal policy keeps the last 10 images per repo).
- **Normal month-to-date accumulation:** Expected usage crossing the early `$5` awareness threshold before any incident exists.

## Immediate Mitigation

Response depends on which threshold fired:

- **`$5` alarm or `$5` budget:** Confirm the spend matches expected baseline usage and verify no unexpected service (NAT Gateway, RDS, Bedrock spike) appears in Cost Explorer.
- **`$20` budget:** Pause non-essential eval runs and load tests. Identify the top-spending service and stop any stray or oversized resource via Terraform/approval.
- **`$40` budget or `$40` 80% forecasted alert:** Treat as urgent. Freeze deploys, review public traffic, and ask the project owner for approval before any destructive teardown or throttling change.

Concrete actions once you identify the driver (obtain owner approval before modifying or deleting cloud resources):

1. **Public API abuse or runaway calls:** Check `Invocations` and API logs for abusive IPs/actors. Consider lowering `max_daily_requests` / `max_daily_spend_microusd` via Terraform (`infra/modules/api/variables.tf`).
2. **Ingestion loop:** Inspect `${var.name_prefix}-ingestion` and `${var.name_prefix}-ingestion-dlq` using [alarm-queue-age.md](alarm-queue-age.md).
3. **Expensive deploy or new resource:** Check recent Terraform applies in GitHub Actions and revert the offending change.
4. **External model provider spike:** Check Gemini/OpenRouter usage dashboards directly; those bills do not appear in AWS Cost Explorer.

## Rollback

If the cost spike started after a deploy that introduced a retry loop, expensive Bedrock model, or unexpected AWS resource, pause new deploys and follow [docs/RUNBOOKS/rollback.md](rollback.md) (Option A for API Lambda image rollback). Revert any Terraform resource additions through Git and Terraform rather than manual console deletion so state stays consistent.

Note that `aws_cloudwatch_metric_alarm.estimated_charges` tracks cumulative monthly charges, so it will remain in `ALARM` until the next billing month resets `EstimatedCharges` below `$5` (it also has no `ok_actions` configured).

## Post-Incident Follow-Up

1. Record the triggering budget/alarm, top AWS service by cost, daily burn rate, and action taken.
2. Verify `include_credit = false` remains set on all three budgets (`$5`, `$20`, `$40`) in `infra/modules/alarms/main.tf`.
3. Update `max_daily_requests`, `max_daily_spend_microusd`, or budget thresholds only via reviewed PRs.
4. Double-check `aws_lambda_function.api` still has no `vpc_config` block and ECR lifecycle policy keeps only 10 images.
5. Note any external provider spend (Gemini/OpenRouter) alongside AWS Cost Explorer totals so the full project cost stays accurate.
