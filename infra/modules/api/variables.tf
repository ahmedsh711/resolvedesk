variable "name_prefix" {
  description = "Resource name prefix (for example, resolvedesk-dev)."
  type        = string
}

variable "env" {
  description = "Deployment environment name (for example, dev or prod)."
  type        = string
}

variable "image_uri" {
  description = "Immutable container image URI (prefer @sha256:... digest) deployed to Lambda."
  type        = string
}

variable "model_mode" {
  description = "Model mode passed to RESOLVEDESK_MODEL_MODE (demo, gemini, or openrouter)."
  type        = string
  default     = "demo"

  validation {
    condition     = contains(["demo", "gemini", "openrouter"], var.model_mode)
    error_message = "model_mode must be one of: demo, gemini, openrouter."
  }
}

variable "cognito_user_pool_id" {
  description = "Cognito User Pool ID for JWT verification."
  type        = string
}

variable "cognito_client_id" {
  description = "Cognito App Client ID for JWT audience verification."
  type        = string
}

variable "cognito_region" {
  description = "AWS region hosting the Cognito User Pool."
  type        = string
}

variable "cors_origins" {
  description = "Allowed CORS origins (CloudFront site URL and optional local dev origin)."
  type        = list(string)
}

variable "max_daily_requests" {
  description = "Daily request cap enforced by the API."
  type        = number
  default     = 500
}

variable "max_daily_spend_microusd" {
  description = "Daily spend cap in micro-USD enforced by the API."
  type        = number
  default     = 1000000
}

variable "database_url_param_name" {
  description = "SSM Parameter Store name holding DATABASE_URL (read at runtime, never stored in Terraform)."
  type        = string
}

variable "enable_bedrock" {
  description = "Grant bedrock:InvokeModel permission to the API Lambda execution role."
  type        = bool
  default     = false
}

variable "bedrock_model_arns" {
  description = "Specific Bedrock foundation model ARNs allowed when enable_bedrock is true."
  type        = list(string)
  default     = []
}

variable "memory_size" {
  description = "Lambda memory allocation in MB."
  type        = number
  default     = 1769
}

variable "timeout" {
  description = "Lambda timeout in seconds."
  type        = number
  default     = 60
}

variable "log_retention_days" {
  description = "CloudWatch log retention in days."
  type        = number
  default     = 14
}

variable "create_ecr_repository" {
  description = "Create a per-environment ECR repository when true; set false when sharing the bootstrap repository."
  type        = bool
  default     = true
}
