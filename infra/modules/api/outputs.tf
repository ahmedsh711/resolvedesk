output "ecr_repository_url" {
  description = "ECR repository URL for the API container image."
  value       = try(aws_ecr_repository.api[0].repository_url, "")
}

output "ecr_repository_arn" {
  description = "ECR repository ARN for the API container image."
  value       = try(aws_ecr_repository.api[0].arn, "")
}

output "function_name" {
  description = "API Lambda function name."
  value       = aws_lambda_function.api.function_name
}

output "function_arn" {
  description = "API Lambda function ARN."
  value       = aws_lambda_function.api.arn
}

output "function_url" {
  description = "Streaming Lambda Function URL endpoint for the API."
  value       = aws_lambda_function_url.api.function_url
}

output "execution_role_arn" {
  description = "IAM execution role ARN for the API Lambda function."
  value       = aws_iam_role.api.arn
}

output "log_group_name" {
  description = "CloudWatch Log Group name for the API Lambda function."
  value       = aws_cloudwatch_log_group.api.name
}
