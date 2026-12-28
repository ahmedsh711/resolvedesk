output "state_bucket_name" {
  description = "Name of the S3 bucket storing Terraform state."
  value       = aws_s3_bucket.tf_state.id
}

output "state_bucket_arn" {
  description = "ARN of the S3 bucket storing Terraform state."
  value       = aws_s3_bucket.tf_state.arn
}

output "oidc_provider_arn" {
  description = "ARN of the GitHub Actions OIDC identity provider."
  value       = local.oidc_provider_arn
}

output "deploy_role_arn" {
  description = "ARN of the IAM role assumed by GitHub Actions for deployments."
  value       = aws_iam_role.github_deploy.arn
}

output "plan_role_arn" {
  description = "ARN of the IAM role assumed by GitHub Actions for pull request plans."
  value       = aws_iam_role.github_plan.arn
}

output "ecr_repository_name" {
  description = "Name of the shared ECR repository for API container images."
  value       = aws_ecr_repository.api.name
}

output "ecr_repository_url" {
  description = "URL of the shared ECR repository for API container images."
  value       = aws_ecr_repository.api.repository_url
}
