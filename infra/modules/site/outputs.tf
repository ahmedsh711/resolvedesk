output "bucket_name" {
  description = "Private S3 bucket holding Next.js static export files."
  value       = aws_s3_bucket.site.id
}

output "bucket_arn" {
  description = "ARN of the static site S3 bucket."
  value       = aws_s3_bucket.site.arn
}

output "distribution_id" {
  description = "CloudFront distribution ID."
  value       = aws_cloudfront_distribution.site.id
}

output "distribution_arn" {
  description = "CloudFront distribution ARN."
  value       = aws_cloudfront_distribution.site.arn
}

output "domain_name" {
  description = "CloudFront distribution domain name."
  value       = aws_cloudfront_distribution.site.domain_name
}

output "site_url" {
  description = "HTTPS URL for the deployed static frontend."
  value       = "https://${aws_cloudfront_distribution.site.domain_name}"
}
