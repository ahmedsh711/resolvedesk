variable "aws_region" {
  description = "AWS region for the dev environment."
  type        = string
  default     = "us-east-1"
}

variable "site_bucket_name" {
  description = "Globally unique S3 bucket name for the dev static website."
  type        = string
}

variable "policy_bucket_name" {
  description = "Globally unique S3 bucket name for dev policy documents."
  type        = string
}

variable "api_image_uri" {
  description = "Immutable ECR image URI (prefer @sha256:...) for the dev API Lambda."
  type        = string
}

variable "ingestion_image_uri" {
  description = "Immutable ECR image URI (prefer @sha256:...) for the dev ingestion Lambda."
  type        = string
}

variable "database_url_param_name" {
  description = "SSM Parameter Store name holding the dev DATABASE_URL."
  type        = string
  default     = "/resolvedesk/dev/database_url"
}

variable "model_mode" {
  description = "Model mode passed to RESOLVEDESK_MODEL_MODE (demo, gemini, or openrouter)."
  type        = string
  default     = "demo"
}

variable "extra_cors_origins" {
  description = "Additional CORS origins allowed by the dev API (for example, local development)."
  type        = list(string)
  default     = ["http://localhost:3000"]
}

variable "extra_callback_urls" {
  description = "Additional OAuth callback/logout URLs for local dev testing."
  type        = list(string)
  default     = ["http://localhost:3000/"]
}

variable "max_daily_requests" {
  description = "Daily request cap enforced by the dev API."
  type        = number
  default     = 500
}

variable "max_daily_spend_microusd" {
  description = "Daily spend cap in micro-USD enforced by the dev API."
  type        = number
  default     = 500000
}

variable "enable_bedrock" {
  description = "Grant bedrock:InvokeModel permission to the dev API Lambda."
  type        = bool
  default     = false
}

variable "bedrock_model_arns" {
  description = "Allowed Bedrock model ARNs when enable_bedrock is true."
  type        = list(string)
  default     = []
}

variable "mfa_configuration" {
  description = "Cognito MFA mode for dev (OFF, OPTIONAL, or ON)."
  type        = string
  default     = "OFF"
}

variable "alert_email" {
  description = "Optional email address for dev budget and CloudWatch alerts."
  type        = string
  default     = ""
}
