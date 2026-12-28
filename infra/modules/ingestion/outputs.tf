output "policy_bucket_name" {
  description = "Private S3 bucket storing policy documents for ingestion."
  value       = aws_s3_bucket.policies.id
}

output "policy_bucket_arn" {
  description = "ARN of the policy documents S3 bucket."
  value       = aws_s3_bucket.policies.arn
}

output "queue_name" {
  description = "Main SQS queue name for policy ingestion."
  value       = aws_sqs_queue.ingestion.name
}

output "queue_arn" {
  description = "Main SQS queue ARN."
  value       = aws_sqs_queue.ingestion.arn
}

output "dlq_name" {
  description = "Dead-letter SQS queue name for failed policy ingestion messages."
  value       = aws_sqs_queue.ingestion_dlq.name
}

output "dlq_arn" {
  description = "Dead-letter SQS queue ARN."
  value       = aws_sqs_queue.ingestion_dlq.arn
}

output "function_name" {
  description = "Ingestion Lambda function name."
  value       = aws_lambda_function.ingestion.function_name
}

output "function_arn" {
  description = "Ingestion Lambda function ARN."
  value       = aws_lambda_function.ingestion.arn
}
