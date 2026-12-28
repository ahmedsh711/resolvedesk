# ResolveDesk Ingestion Queue Age Alarm Runbook

This runbook covers triage and recovery when the policy ingestion SQS queue age alarm fires.

## Alarm Details

| Setting | Value |
|---|---|
| Terraform resource | `aws_cloudwatch_metric_alarm.ingestion_queue_age` (`infra/modules/alarms/main.tf`) |
| Alarm name | `${var.name_prefix}-ingestion-queue-age` (for example `resolvedesk-dev-ingestion-queue-age` or `resolvedesk-prod-ingestion-queue-age`) |
| Namespace | `AWS/SQS` |
| Metric name | `ApproximateAgeOfOldestMessage` |
| Statistic | `Maximum` |
| Dimension | `QueueName = <QUEUE_NAME>` (`${var.name_prefix}-ingestion`) |
| Period | `300` seconds (5 minutes) |
| Threshold | `300` seconds (5 minutes, default of `var.ingestion_queue_age_threshold_seconds` in `infra/modules/alarms/variables.tf`) |
| Comparison operator | `GreaterThanThreshold` |
| Evaluation periods | `2` consecutive 5-minute periods (10 minutes total) |
| Missing data behavior | `notBreaching` |
| Actions | `alarm_actions` and `ok_actions` publish to SNS topic `${var.name_prefix}-alerts` |

Related ingestion resources (`infra/modules/ingestion/main.tf`):

- Main queue: `${var.name_prefix}-ingestion` (`visibility_timeout_seconds = 720`, `message_retention_seconds = 345600` / 4 days).
- Dead-letter queue (DLQ): `${var.name_prefix}-ingestion-dlq` (`message_retention_seconds = 1209600` / 14 days, `maxReceiveCount = 3`).
- Consumer Lambda: `${var.name_prefix}-ingestion` (`timeout = 120` seconds, `memory_size = 512` MB, `batch_size = 1`).
- Trigger: S3 `s3:ObjectCreated:*` events from the environment policy bucket send messages to the main queue.

## Customer Impact

- Chat, authentication, and banking actions continue working normally.
- Newly uploaded or updated policy documents are delayed or missing from retrieval until the queue drains.
- Customers asking about a recently changed bank policy may receive answers grounded in the previous policy version.
- If a message fails 3 times, SQS moves it to `${var.name_prefix}-ingestion-dlq`, where it stays for 14 days without being retried automatically.

## First 5 Minutes

All commands below are read-only. Set the target values first:

```bash
AWS_REGION="<AWS_REGION>"
ENV="<ENV>" # dev or prod
QUEUE_URL="https://sqs.${AWS_REGION}.amazonaws.com/<ACCOUNT_ID>/resolvedesk-${ENV}-ingestion"
DLQ_URL="https://sqs.${AWS_REGION}.amazonaws.com/<ACCOUNT_ID>/resolvedesk-${ENV}-ingestion-dlq"
INGESTION_FUNCTION="resolvedesk-${ENV}-ingestion"
ALARM_NAME="resolvedesk-${ENV}-ingestion-queue-age"
```

1. Confirm alarm state and reason:

   ```bash
   aws cloudwatch describe-alarms \
     --region "${AWS_REGION}" \
     --alarm-names "${ALARM_NAME}" \
     --query 'MetricAlarms[0].[AlarmName,StateValue,StateUpdatedTimestamp,StateReason]' \
     --output table
   ```

2. Check message counts on both the main queue and the DLQ:

   ```bash
   aws sqs get-queue-attributes \
     --region "${AWS_REGION}" \
     --queue-url "${QUEUE_URL}" \
     --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible ApproximateNumberOfMessagesDelayed \
     --output table

   aws sqs get-queue-attributes \
     --region "${AWS_REGION}" \
     --queue-url "${DLQ_URL}" \
     --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
     --output table
   ```

3. Check that the SQS event source mapping on the ingestion Lambda is `Enabled`:

   ```bash
   aws lambda list-event-source-mappings \
     --region "${AWS_REGION}" \
     --function-name "${INGESTION_FUNCTION}" \
     --query 'EventSourceMappings[].[UUID,State,StateTransitionReason,BatchSize,LastModified]' \
     --output table
   ```

4. Check ingestion Lambda errors and recent log lines:

   ```bash
   aws logs filter-log-events \
     --region "${AWS_REGION}" \
     --log-group-name "/aws/lambda/${INGESTION_FUNCTION}" \
     --start-time "$(( $(date -u +%s) * 1000 - 1800000 ))" \
     --filter-pattern '?ERROR ?Traceback ?"Task timed out" ?Exception' \
     --limit 50 \
     --query 'events[].[timestamp,message]' \
     --output text
   ```

5. Check the ingestion Lambda configuration (timeout must remain lower than queue `visibility_timeout_seconds` of `720` seconds):

   ```bash
   aws lambda get-function-configuration \
     --region "${AWS_REGION}" \
     --function-name "${INGESTION_FUNCTION}" \
     --query '[LastUpdateStatus,LastModified,MemorySize,Timeout,CodeSha256]' \
     --output table
   ```

## Common Root Causes

- **Poison-pill policy file:** A malformed JSON/text document or unexpected encoding causes the ingestion Lambda to crash on every retry until `maxReceiveCount = 3` moves it to the DLQ. With `visibility_timeout_seconds = 720`, three retries can keep a message older than 300 seconds for 24+ minutes before it leaves the main queue.
- **Database outage or SSM error:** Postgres is unreachable, locked, or `DATABASE_URL_PARAM_NAME` cannot be read or parsed.
- **Disabled event source mapping:** The SQS trigger from `${var.name_prefix}-ingestion` into the ingestion Lambda was disabled or failed validation.
- **Embedding or chunking slowness / timeout:** A large policy upload hits the `120`-second ingestion Lambda timeout or runs out of `512` MB memory.
- **Bad ingestion image deploy:** A broken `ingestion_image_uri` fails at startup or cannot import `resolvedesk_bank.policy_ingestion`.
- **Large batch upload:** Many policy files uploaded at once are processed one at a time because `batch_size = 1`.

## Immediate Mitigation

1. **Database or SSM issue:** Restore Postgres access and verify `/resolvedesk/${ENV}/` parameters exist (do not print secret values):

   ```bash
   aws ssm describe-parameters \
     --region "${AWS_REGION}" \
     --parameter-filters "Key=Name,Option=BeginsWith,Values=/resolvedesk/${ENV}/" \
     --query 'Parameters[].[Name,LastModifiedDate,Version]' \
     --output table
   ```

2. **Bad ingestion Lambda deploy:** Roll back `ingestion_image_uri` to the previous immutable ECR digest using Terraform (see Rollback below).
3. **Inspect DLQ messages without deleting them:** Wait until you have read the failure error in CloudWatch Logs first. If you need to see which S3 object key failed, peek with a short visibility timeout or use the AWS Console SQS "Poll for messages" view, then fix the bad file in S3.
4. **Do not purge the main queue or DLQ** unless you have verified every object is still in the policy bucket and you plan to re-ingest them intentionally.
5. **Re-drive after the root cause is fixed:** Once the Lambda or bad document is fixed, start an SQS DLQ redrive back to `${var.name_prefix}-ingestion` (or re-upload the corrected document to S3). `resolvedesk_bank.policy_ingestion` is idempotent, so re-processing the same valid document is safe.

## Rollback

The rollback procedure in [docs/RUNBOOKS/rollback.md](rollback.md) focuses on the API Lambda (`Option A`), the static website (`Option B`), and database migrations (`Option C`).

For the ingestion Lambda, apply the same immutable-digest rule as Option A in [docs/RUNBOOKS/rollback.md](rollback.md): initialize Terraform for `infra/envs/${ENV}`, then re-apply with the previous known good `-var="ingestion_image_uri=${PREVIOUS_INGESTION_IMAGE_URI}"`. Verify `LastUpdateStatus` is `Successful`, confirm the event source mapping is `Enabled`, and watch `ApproximateAgeOfOldestMessage` drop below `300` seconds for two consecutive 5-minute periods.

## Post-Incident Follow-Up

1. Record the failed S3 object key (if any), CloudWatch trace/error message, DLQ count before and after recovery, and elapsed recovery time.
2. Confirm the expected policy documents and chunks exist in Postgres after draining the queue and DLQ.
3. Add input validation or a regression test for any malformed policy file that caused a poison-pill loop.
4. Confirm `visibility_timeout_seconds` remains greater than the ingestion Lambda `timeout` (enforced by a Terraform precondition in `infra/modules/ingestion/main.tf`).
5. Confirm `${var.name_prefix}-ingestion-dlq` is empty once redrive finishes.
