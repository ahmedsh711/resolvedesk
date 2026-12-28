variable "name_prefix" {
  description = "Resource name prefix (for example, resolvedesk-dev)."
  type        = string
}

variable "callback_urls" {
  description = "Allowed OAuth2/PKCE redirect callback URLs for the web client."
  type        = list(string)
}

variable "logout_urls" {
  description = "Allowed OAuth2 sign-out URLs for the web client."
  type        = list(string)
}

variable "mfa_configuration" {
  description = "Cognito MFA mode (OFF, OPTIONAL, or ON)."
  type        = string
  default     = "OPTIONAL"

  validation {
    condition     = contains(["OFF", "OPTIONAL", "ON"], var.mfa_configuration)
    error_message = "mfa_configuration must be OFF, OPTIONAL, or ON."
  }
}

variable "domain_prefix" {
  description = "Optional custom Cognito Hosted UI domain prefix."
  type        = string
  default     = ""

  validation {
    condition     = var.domain_prefix == "" || can(regex("^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", var.domain_prefix))
    error_message = "domain_prefix must be empty or a valid 1-63 character lowercase alphanumeric/hyphen label."
  }
}
