output "user_pool_id" {
  description = "Cognito User Pool ID."
  value       = aws_cognito_user_pool.this.id
}

output "user_pool_arn" {
  description = "Cognito User Pool ARN."
  value       = aws_cognito_user_pool.this.arn
}

output "client_id" {
  description = "Cognito public PKCE SPA app client ID."
  value       = aws_cognito_user_pool_client.web.id
}

output "groups" {
  description = "Cognito role groups created for ResolveDesk."
  value = [
    aws_cognito_user_group.customer.name,
    aws_cognito_user_group.staff.name,
    aws_cognito_user_group.manager.name,
  ]
}
