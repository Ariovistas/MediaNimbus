# S3 ObjectCreated -> SQS (with DLQ) -> Lambda intake (partial batch failures).
variable "name" { type = string }
variable "input_bucket" { type = string }
variable "input_bucket_arn" { type = string }
variable "lambda_zip" {
  type        = string
  description = "Path to the packaged intake function (built by CI, never committed)."
}
variable "lambda_role_arn" { type = string }
variable "tags" {
  type    = map(string)
  default = {}
}

resource "aws_sqs_queue" "dlq" {
  name                      = "${var.name}-intake-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
  tags                      = var.tags
}

resource "aws_sqs_queue" "intake" {
  name                       = "${var.name}-intake"
  visibility_timeout_seconds = 120
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = 5
  })
  tags = var.tags
}

data "aws_iam_policy_document" "allow_s3" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.intake.arn]
    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [var.input_bucket_arn]
    }
  }
}

resource "aws_sqs_queue_policy" "intake" {
  queue_url = aws_sqs_queue.intake.id
  policy    = data.aws_iam_policy_document.allow_s3.json
}

resource "aws_s3_bucket_notification" "input" {
  bucket = var.input_bucket
  queue {
    queue_arn     = aws_sqs_queue.intake.arn
    events        = ["s3:ObjectCreated:*"]
    filter_prefix = "input/"
  }
  depends_on = [aws_sqs_queue_policy.intake]
}

resource "aws_lambda_function" "intake" {
  function_name                  = "${var.name}-intake"
  role                           = var.lambda_role_arn
  runtime                        = "python3.12"
  handler                        = "medianimbus.adapters.lambda_intake.handler"
  filename                       = var.lambda_zip
  timeout                        = 60
  memory_size                    = 256
  reserved_concurrent_executions = 2
  environment {
    variables = {
      MEDIANIMBUS_S3_BUCKET = var.input_bucket
    }
  }
  tags = var.tags
}

resource "aws_lambda_event_source_mapping" "intake" {
  event_source_arn        = aws_sqs_queue.intake.arn
  function_name           = aws_lambda_function.intake.arn
  batch_size              = 10
  function_response_types = ["ReportBatchItemFailures"]
}

output "queue_arn" { value = aws_sqs_queue.intake.arn }
output "dlq_name" { value = aws_sqs_queue.dlq.name }
output "function_name" { value = aws_lambda_function.intake.function_name }
