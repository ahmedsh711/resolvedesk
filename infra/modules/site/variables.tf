variable "name_prefix" {
  description = "Resource name prefix (for example, resolvedesk-dev)."
  type        = string
}

variable "bucket_name" {
  description = "Globally unique name for the private static site S3 bucket."
  type        = string
}

variable "price_class" {
  description = "CloudFront price class."
  type        = string
  default     = "PriceClass_100"
}

variable "force_destroy" {
  description = "Allow Terraform to destroy non-empty site buckets (keep false for prod)."
  type        = bool
  default     = false
}
