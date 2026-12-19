# MediaNimbus sandbox environment. NOT APPLIED by this repository.
# Every module is gated by var.deploy (default false), so `terraform plan` with the
# defaults creates nothing. See docs/deployment.md for the deploy and teardown runbook.

locals {
  n    = var.deploy ? 1 : 0
  tags = { project = var.name, environment = "sandbox", managed_by = "terraform" }
}

module "storage" {
  source = "../../modules/storage"
  count  = local.n
  name   = var.name
  tags   = local.tags
}

module "identity" {
  source = "../../modules/identity"
  count  = local.n
  name   = var.name
  tags   = local.tags
}

module "compute" {
  source             = "../../modules/compute"
  count              = local.n
  name               = var.name
  image              = var.worker_image
  execution_role_arn = aws_iam_role.task_execution[0].arn
  task_role_arn      = aws_iam_role.worker[0].arn
  tags               = local.tags
}

module "intake" {
  source           = "../../modules/intake"
  count            = local.n
  name             = var.name
  input_bucket     = module.storage[0].input_bucket
  input_bucket_arn = module.storage[0].input_bucket_arn
  lambda_zip       = var.intake_lambda_zip
  lambda_role_arn  = aws_iam_role.intake[0].arn
  tags             = local.tags
}

module "workflow" {
  source                     = "../../modules/workflow"
  count                      = local.n
  name                       = var.name
  role_arn                   = aws_iam_role.workflow[0].arn
  cluster_arn                = module.compute[0].cluster_arn
  worker_task_definition_arn = module.compute[0].task_definition_arn
  control_function_arn       = var.control_function_arn
  private_subnets            = var.private_subnets
  tags                       = local.tags
}

module "cdn" {
  source                  = "../../modules/cdn"
  count                   = local.n
  name                    = var.name
  output_bucket           = module.storage[0].output_bucket
  output_bucket_arn       = module.storage[0].output_bucket_arn
  output_bucket_domain    = module.storage[0].output_bucket_domain
  playback_public_key_pem = var.playback_public_key_pem
  tags                    = local.tags
}

module "observability" {
  source               = "../../modules/observability"
  count                = local.n
  name                 = var.name
  dlq_name             = module.intake[0].dlq_name
  state_machine_arn    = module.workflow[0].state_machine_arn
  intake_function_name = module.intake[0].function_name
  alarm_email          = var.alarm_email
  tags                 = local.tags
}

module "budget" {
  source            = "../../modules/budget"
  count             = local.n
  name              = var.name
  monthly_limit_usd = var.monthly_limit_usd
  alarm_email       = var.alarm_email
}
