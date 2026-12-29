variable "aws_region" {
  description = "AWS region hosting the Terraform state bucket."
  type        = string
  default     = "us-east-1"
}

variable "state_bucket_name" {
  description = "Globally unique name for the private S3 Terraform state bucket."
  type        = string

  validation {
    condition     = length(var.state_bucket_name) >= 3 && length(var.state_bucket_name) <= 63
    error_message = "state_bucket_name must be between 3 and 63 characters."
  }
}

variable "github_repository" {
  description = "GitHub repository in owner/name format allowed to assume OIDC roles."
  type        = string
  default     = "ahmedsh711/resolvedesk"
}

variable "github_oidc_subject_prefix" {
  description = "Optional immutable GitHub Actions OIDC subject prefix (for example repo:owner@id/name@id). Defaults to repo:<github_repository>."
  type        = string
  default     = ""
}

variable "deploy_role_name" {
  description = "IAM role name assumed by GitHub Actions for deployments."
  type        = string
  default     = "github-deploy-role"
}

variable "plan_role_name" {
  description = "IAM role name assumed by GitHub Actions for pull request plans."
  type        = string
  default     = "github-plan-role"
}

variable "manage_oidc_provider" {
  description = "Set to false if the GitHub Actions OIDC provider already exists in the account."
  type        = bool
  default     = true
}

variable "existing_oidc_provider_arn" {
  description = "ARN of an existing GitHub Actions OIDC provider when manage_oidc_provider is false."
  type        = string
  default     = ""
}

variable "ecr_repository_name" {
  description = "Shared immutable ECR repository name for API container images."
  type        = string
  default     = "resolvedesk-api"

  validation {
    condition     = startswith(var.ecr_repository_name, "resolvedesk-")
    error_message = "ecr_repository_name must start with resolvedesk-."
  }
}
