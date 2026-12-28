variable "name_prefix" {
  description = "Resource name prefix (for example, resolvedesk-dev)."
  type        = string
}

variable "api_function_name" {
  description = "Name of the API Lambda function to monitor."
  type        = string
}

variable "ingestion_queue_name" {
  description = "Name of the main SQS ingestion queue to monitor."
  type        = string
}

variable "alert_email" {
  description = "Optional email address subscribed to the SNS alerts topic (leave empty to skip)."
  type        = string
  default     = ""
}

variable "api_error_rate_threshold_percent" {
  description = "API Lambda error rate percentage threshold."
  type        = number
  default     = 5
}

variable "api_p95_latency_threshold_ms" {
  description = "API Lambda p95 duration threshold in milliseconds."
  type        = number
  default     = 10000
}

variable "ingestion_queue_age_threshold_seconds" {
  description = "SQS ApproximateAgeOfOldestMessage threshold in seconds."
  type        = number
  default     = 300
}

variable "estimated_charges_threshold_usd" {
  description = "AWS/Billing EstimatedCharges alarm threshold in USD (requires us-east-1 billing metrics enabled)."
  type        = number
  default     = 5
}
