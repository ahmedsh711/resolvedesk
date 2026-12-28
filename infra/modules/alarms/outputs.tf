output "alerts_topic_arn" {
  description = "SNS topic ARN receiving budget and CloudWatch alarms."
  value       = aws_sns_topic.alerts.arn
}

output "budget_names" {
  description = "Names of the monthly AWS Budgets alerts ($5, $20, $40)."
  value       = [for b in aws_budgets_budget.monthly : b.name]
}

output "alarm_names" {
  description = "Names of the CloudWatch Metric Alarms."
  value = [
    aws_cloudwatch_metric_alarm.api_error_rate.alarm_name,
    aws_cloudwatch_metric_alarm.api_p95_latency.alarm_name,
    aws_cloudwatch_metric_alarm.ingestion_queue_age.alarm_name,
    aws_cloudwatch_metric_alarm.estimated_charges.alarm_name,
  ]
}
