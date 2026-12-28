variable "name_prefix" {
  description = "Resource name prefix (for example, resolvedesk-dev)."
  type        = string
}

variable "env" {
  description = "Deployment environment name (for example, dev or prod)."
  type        = string
}

variable "policy_bucket_name" {
  description = "Globally unique name for the private S3 bucket storing policy documents."
  type        = string
}

variable "image_uri" {
  description = "Container image URI for the policy ingestion Lambda function."
  type        = string
}

variable "database_url_param_name" {
  description = "SSM Parameter Store name holding DATABASE_URL (read at runtime, never stored in Terraform)."
  type        = string
}

variable "memory_size" {
  description = "Ingestion Lambda memory allocation in MB."
  type        = number
  default     = 512
}

variable "timeout" {
  description = "Ingestion Lambda timeout in seconds (must be below queue visibility timeout)."
  type        = number
  default     = 120
}

variable "log_retention_days" {
  description = "CloudWatch log retention in days."
  type        = number
  default     = 14
}

variable "force_destroy" {
  description = "Allow Terraform to destroy non-empty policy buckets (keep false for prod)."
  type        = bool
  default     = false
}
