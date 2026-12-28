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
}
