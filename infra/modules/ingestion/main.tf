data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

data "aws_region" "current" {}

locals {
  account_id    = data.aws_caller_identity.current.account_id
  partition     = data.aws_partition.current.partition
  region        = data.aws_region.current.region
  function_name = "${var.name_prefix}-ingestion"
  ssm_prefix    = "arn:${local.partition}:ssm:${local.region}:${local.account_id}:parameter/resolvedesk/${var.env}/*"
}

resource "aws_s3_bucket" "policies" {
  bucket        = var.policy_bucket_name
  force_destroy = var.force_destroy
}

resource "aws_s3_bucket_versioning" "policies" {
  bucket = aws_s3_bucket.policies.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "policies" {
  bucket = aws_s3_bucket.policies.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "policies" {
  bucket                  = aws_s3_bucket.policies.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

data "aws_iam_policy_document" "policies_bucket_policy" {
  statement {
    sid    = "DenyInsecureTransport"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions = ["s3:*"]

    resources = [
      aws_s3_bucket.policies.arn,
      "${aws_s3_bucket.policies.arn}/*",
    ]

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "policies" {
  bucket = aws_s3_bucket.policies.id
  policy = data.aws_iam_policy_document.policies_bucket_policy.json
}

resource "aws_sqs_queue" "ingestion_dlq" {
  name                      = "${var.name_prefix}-ingestion-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "ingestion" {
  name                       = "${var.name_prefix}-ingestion"
  visibility_timeout_seconds = var.visibility_timeout_seconds
  message_retention_seconds  = 345600
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.ingestion_dlq.arn
    maxReceiveCount     = 3
  })

  lifecycle {
    precondition {
      condition     = var.timeout < var.visibility_timeout_seconds
      error_message = "Ingestion Lambda timeout must be lower than the SQS queue visibility_timeout_seconds."
    }
  }
}

data "aws_iam_policy_document" "allow_s3_to_sqs" {
  statement {
    sid    = "AllowPolicyBucketSendMessage"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }

    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.ingestion.arn]

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_s3_bucket.policies.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_sqs_queue_policy" "ingestion" {
  queue_url = aws_sqs_queue.ingestion.id
  policy    = data.aws_iam_policy_document.allow_s3_to_sqs.json
}

resource "aws_s3_bucket_notification" "policy_uploads" {
  bucket = aws_s3_bucket.policies.id

  queue {
    queue_arn = aws_sqs_queue.ingestion.arn
    events    = ["s3:ObjectCreated:*"]
  }

  depends_on = [aws_sqs_queue_policy.ingestion]
}

resource "aws_cloudwatch_log_group" "ingestion" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ingestion" {
  name               = "${var.name_prefix}-ingestion-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "ingestion_permissions" {
  statement {
    sid    = "CloudWatchLogs"
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = [
      "${aws_cloudwatch_log_group.ingestion.arn}:*",
    ]
  }

  statement {
    sid    = "PolicyBucketReadOnly"
    effect = "Allow"
    actions = [
      "s3:GetObject",
      "s3:ListBucket",
    ]
    resources = [
      aws_s3_bucket.policies.arn,
      "${aws_s3_bucket.policies.arn}/*",
    ]
  }

  statement {
    sid    = "IngestionQueueConsume"
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [
      aws_sqs_queue.ingestion.arn,
    ]
  }

  statement {
    sid    = "SsmParameterRead"
    effect = "Allow"
    actions = [
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
    ]
    resources = [
      local.ssm_prefix,
    ]
  }
}

resource "aws_iam_role_policy" "ingestion" {
  name   = "${var.name_prefix}-ingestion-policy"
  role   = aws_iam_role.ingestion.id
  policy = data.aws_iam_policy_document.ingestion_permissions.json
}

resource "aws_lambda_function" "ingestion" {
  function_name = local.function_name
  role          = aws_iam_role.ingestion.arn
  package_type  = "Image"
  image_uri     = var.image_uri
  architectures = ["x86_64"]
  memory_size   = var.memory_size
  timeout       = var.timeout

  image_config {
    entry_point = ["/app/.venv/bin/python", "-m", "awslambdaric"]
    command     = ["resolvedesk_api.ingestion_handler.lambda_handler"]
  }

  environment {
    variables = {
      POLICY_BUCKET_NAME      = aws_s3_bucket.policies.id
      DATABASE_URL_PARAM_NAME = var.database_url_param_name
      FASTEMBED_CACHE_PATH    = "/tmp/fastembed_cache"
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.ingestion,
    aws_iam_role_policy.ingestion,
  ]
}

resource "aws_lambda_event_source_mapping" "ingestion" {
  event_source_arn        = aws_sqs_queue.ingestion.arn
  function_name           = aws_lambda_function.ingestion.arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]
}
