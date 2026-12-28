variable "aws_region" {
  description = "AWS region for the prod environment."
  type        = string
  default     = "us-east-1"
}

variable "site_bucket_name" {
  description = "Globally unique S3 bucket name for the prod static website."
  type        = string
}

variable "policy_bucket_name" {
  description = "Globally unique S3 bucket name for prod policy documents."
  type        = string
}

variable "api_image_uri" {
  description = "Immutable ECR image URI (@sha256:...) promoted from dev for the prod API Lambda."
  type        = string
}

variable "ingestion_image_uri" {
  description = "Immutable ECR image URI (@sha256:...) for the prod ingestion Lambda."
  type        = string
}

variable "database_url_param_name" {
  description = "SSM Parameter Store name holding the prod DATABASE_URL."
  type        = string
  default     = "/resolvedesk/prod/database_url"
}

variable "model_mode" {
  description = "Model mode passed to RESOLVEDESK_MODEL_MODE (demo, gemini, or openrouter)."
  type        = string
  default     = "demo"
}

variable "extra_cors_origins" {
  description = "Additional CORS origins allowed by the prod API (keep empty unless custom domain added)."
  type        = list(string)
  default     = []
}

variable "extra_callback_urls" {
  description = "Additional OAuth callback/logout URLs for prod (keep empty unless custom domain added)."
  type        = list(string)
  default     = []
}

variable "max_daily_requests" {
  description = "Daily request cap enforced by the prod API."
  type        = number
  default     = 500
}

variable "max_daily_spend_microusd" {
  description = "Daily spend cap in micro-USD enforced by the prod API."
  type        = number
  default     = 1000000
}

variable "enable_bedrock" {
  description = "Grant bedrock:InvokeModel permission to the prod API Lambda."
  type        = bool
  default     = false
}

variable "bedrock_model_arns" {
  description = "Allowed Bedrock model ARNs when enable_bedrock is true."
  type        = list(string)
  default     = []
}

variable "mfa_configuration" {
  description = "Cognito MFA mode for prod (OFF, OPTIONAL, or ON)."
  type        = string
  default     = "OPTIONAL"
}

variable "alert_email" {
  description = "Optional email address for prod budget and CloudWatch alerts."
  type        = string
  default     = ""
}
