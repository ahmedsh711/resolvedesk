locals {
  env         = "prod"
  name_prefix = "resolvedesk-${local.env}"
}

module "site" {
  source = "../../modules/site"

  name_prefix   = local.name_prefix
  bucket_name   = var.site_bucket_name
  price_class   = "PriceClass_100"
  force_destroy = false
}

module "login" {
  source = "../../modules/login"

  name_prefix       = local.name_prefix
  callback_urls     = concat(["${module.site.site_url}/"], var.extra_callback_urls)
  logout_urls       = concat(["${module.site.site_url}/"], var.extra_callback_urls)
  mfa_configuration = var.mfa_configuration
}

module "api" {
  source = "../../modules/api"

  name_prefix              = local.name_prefix
  env                      = local.env
  image_uri                = var.api_image_uri
  model_mode               = var.model_mode
  cognito_user_pool_id     = module.login.user_pool_id
  cognito_client_id        = module.login.client_id
  cognito_region           = var.aws_region
  cors_origins             = concat([module.site.site_url], var.extra_cors_origins)
  max_daily_requests       = var.max_daily_requests
  max_daily_spend_microusd = var.max_daily_spend_microusd
  database_url_param_name  = var.database_url_param_name
  enable_bedrock           = var.enable_bedrock
  bedrock_model_arns       = var.bedrock_model_arns
  create_ecr_repository    = false
}

module "ingestion" {
  source = "../../modules/ingestion"

  name_prefix             = local.name_prefix
  env                     = local.env
  policy_bucket_name      = var.policy_bucket_name
  image_uri               = var.ingestion_image_uri
  database_url_param_name = var.database_url_param_name
  force_destroy           = false
}

module "alarms" {
  source = "../../modules/alarms"

  name_prefix          = local.name_prefix
  api_function_name    = module.api.function_name
  ingestion_queue_name = module.ingestion.queue_name
  alert_email          = var.alert_email
}
