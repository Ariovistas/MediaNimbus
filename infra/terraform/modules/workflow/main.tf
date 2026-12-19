# Step Functions Standard workflow rendered from ../../stepfunctions/media-job.asl.json.
variable "name" { type = string }
variable "role_arn" { type = string }
variable "cluster_arn" { type = string }
variable "worker_task_definition_arn" { type = string }
variable "control_function_arn" { type = string }
variable "private_subnets" { type = list(string) }
variable "log_retention_days" {
  type    = number
  default = 14
}
variable "tags" {
  type    = map(string)
  default = {}
}

resource "aws_cloudwatch_log_group" "sfn" {
  name              = "/aws/vendedlogs/states/${var.name}-media"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_sfn_state_machine" "media" {
  name     = "${var.name}-media"
  role_arn = var.role_arn
  type     = "STANDARD"
  definition = templatefile("${path.module}/../../../stepfunctions/media-job.asl.json", {
    cluster_arn                = var.cluster_arn
    worker_task_definition_arn = var.worker_task_definition_arn
    control_function_arn       = var.control_function_arn
    private_subnets_json       = jsonencode(var.private_subnets)
  })
  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.sfn.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }
  tags = var.tags
}

output "state_machine_arn" { value = aws_sfn_state_machine.media.arn }
