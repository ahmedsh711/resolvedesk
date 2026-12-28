output "site_url" {
  description = "HTTPS URL for the dev static frontend."
  value       = module.site.site_url
}

output "site_bucket_name" {
  description = "S3 bucket name for dev static export uploads."
  value       = module.site.bucket_name
}

output "cloudfront_distribution_id" {
  description = "CloudFront distribution ID for cache invalidation."
  value       = module.site.distribution_id
}

output "api_function_url" {
  description = "Streaming Function URL for the dev API Lambda."
  value       = module.api.function_url
}

output "api_ecr_repository_url" {
  description = "ECR repository URL for the dev API container image."
  value       = module.api.ecr_repository_url
}

output "cognito_user_pool_id" {
  description = "Dev Cognito User Pool ID."
  value       = module.login.user_pool_id
}

output "cognito_client_id" {
  description = "Dev Cognito SPA App Client ID."
  value       = module.login.client_id
}

output "cognito_domain_url" {
  description = "HTTPS base URL for the dev Cognito Hosted UI domain."
  value       = module.login.cognito_domain_url
}

output "policy_bucket_name" {
  description = "Private S3 bucket holding dev policy documents."
  value       = module.ingestion.policy_bucket_name
}

output "ingestion_queue_arn" {
  description = "Dev SQS policy ingestion queue ARN."
  value       = module.ingestion.queue_arn
}

output "alerts_topic_arn" {
  description = "Dev SNS alerts topic ARN."
  value       = module.alarms.alerts_topic_arn
}
