data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

data "aws_region" "current" {}

locals {
  account_id    = data.aws_caller_identity.current.account_id
  partition     = data.aws_partition.current.partition
  region        = data.aws_region.current.region
  function_name = "${var.name_prefix}-api"
  ssm_prefix    = "arn:${local.partition}:ssm:${local.region}:${local.account_id}:parameter/resolvedesk/${var.env}/*"
}

resource "aws_ecr_repository" "api" {
  count = var.create_ecr_repository ? 1 : 0

  name                 = "${var.name_prefix}-api"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "api" {
  count = var.create_ecr_repository ? 1 : 0

  repository = aws_ecr_repository.api[0].name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep the last 10 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 10
        }
        action = {
          type = "expire"
        }
      }
    ]
  })
}

data "aws_iam_policy_document" "ecr_lambda_pull" {
  count = var.create_ecr_repository ? 1 : 0

  statement {
    sid    = "AllowLambdaPullImage"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    actions = [
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_ecr_repository_policy" "api" {
  count = var.create_ecr_repository ? 1 : 0

  repository = aws_ecr_repository.api[0].name
  policy     = data.aws_iam_policy_document.ecr_lambda_pull[0].json
}

resource "aws_cloudwatch_log_group" "api" {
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

resource "aws_iam_role" "api" {
  name               = "${var.name_prefix}-api-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "api_permissions" {
  statement {
    sid    = "CloudWatchLogs"
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = [
      "${aws_cloudwatch_log_group.api.arn}:*",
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

  dynamic "statement" {
    for_each = var.enable_bedrock && length(var.bedrock_model_arns) > 0 ? [1] : []

    content {
      sid       = "BedrockInvokeModel"
      effect    = "Allow"
      actions   = ["bedrock:InvokeModel"]
      resources = var.bedrock_model_arns
    }
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "${var.name_prefix}-api-policy"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api_permissions.json
}

# IMPORTANT: Do NOT add a vpc_config block here.
# Lambda Function URLs cannot stream responses inside a VPC, and staying outside
# a VPC avoids the recurring NAT Gateway cost.
resource "aws_lambda_function" "api" {
  function_name = local.function_name
  role          = aws_iam_role.api.arn
  package_type  = "Image"
  image_uri     = var.image_uri
  architectures = ["x86_64"]
  memory_size   = var.memory_size
  timeout       = var.timeout

  environment {
    variables = {
      RESOLVEDESK_LOCAL_AUTH               = "0"
      RESOLVEDESK_MODEL_MODE               = var.model_mode
      COGNITO_USER_POOL_ID                 = var.cognito_user_pool_id
      COGNITO_CLIENT_ID                    = var.cognito_client_id
      COGNITO_REGION                       = var.cognito_region
      RESOLVEDESK_MAX_DAILY_REQUESTS       = tostring(var.max_daily_requests)
      RESOLVEDESK_MAX_DAILY_SPEND_MICROUSD = tostring(var.max_daily_spend_microusd)
      RESOLVEDESK_CORS_ORIGINS             = join(",", var.cors_origins)
      DATABASE_URL_PARAM_NAME              = var.database_url_param_name
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.api,
    aws_iam_role_policy.api,
  ]
}

# Leave CORS unset on the Function URL so FastAPI CORSMiddleware is the single
# source of truth for CORS headers (avoids duplicate Access-Control-Allow-Origin).
resource "aws_lambda_function_url" "api" {
  function_name      = aws_lambda_function.api.function_name
  authorization_type = "NONE"
  invoke_mode        = "RESPONSE_STREAM"
}

resource "aws_lambda_permission" "function_url_public" {
  statement_id           = "FunctionURLAllowPublicAccess"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.api.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "function_url_invoke_public" {
  statement_id             = "FunctionURLInvokeAllowPublicAccess"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.api.function_name
  principal                = "*"
  invoked_via_function_url = true
}
