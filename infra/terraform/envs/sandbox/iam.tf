# Least-privilege roles. Each role can touch only this environment's buckets, queue and logs.

data "aws_iam_policy_document" "assume_lambda" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "assume_ecs_tasks" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "assume_states" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "intake" {
  count              = local.n
  name               = "${var.name}-intake"
  assume_role_policy = data.aws_iam_policy_document.assume_lambda.json
}

data "aws_iam_policy_document" "intake" {
  count = local.n
  statement {
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [module.intake[0].queue_arn]
  }
  statement {
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${var.region}:*:log-group:/aws/lambda/${var.name}-intake*"]
  }
}

resource "aws_iam_role_policy" "intake" {
  count  = local.n
  role   = aws_iam_role.intake[0].id
  policy = data.aws_iam_policy_document.intake[0].json
}

resource "aws_iam_role" "task_execution" {
  count              = local.n
  name               = "${var.name}-task-exec"
  assume_role_policy = data.aws_iam_policy_document.assume_ecs_tasks.json
}

resource "aws_iam_role_policy_attachment" "task_execution" {
  count      = local.n
  role       = aws_iam_role.task_execution[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role" "worker" {
  count              = local.n
  name               = "${var.name}-worker"
  assume_role_policy = data.aws_iam_policy_document.assume_ecs_tasks.json
}

data "aws_iam_policy_document" "worker" {
  count = local.n
  statement {
    sid       = "ReadCommittedSources"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.storage[0].input_bucket_arn}/input/*"]
  }
  statement {
    sid       = "WriteStagingAndPublished"
    actions   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
    resources = ["${module.storage[0].output_bucket_arn}/staging/*", "${module.storage[0].output_bucket_arn}/published/*"]
  }
  statement {
    sid       = "ListOwnPrefixes"
    actions   = ["s3:ListBucket", "s3:ListBucketVersions"]
    resources = [module.storage[0].input_bucket_arn, module.storage[0].output_bucket_arn]
  }
  statement {
    sid       = "Heartbeat"
    actions   = ["states:SendTaskHeartbeat", "states:SendTaskSuccess", "states:SendTaskFailure"]
    resources = ["*"] # task tokens are not resource-scoped in IAM
  }
}

resource "aws_iam_role_policy" "worker" {
  count  = local.n
  role   = aws_iam_role.worker[0].id
  policy = data.aws_iam_policy_document.worker[0].json
}

resource "aws_iam_role" "workflow" {
  count              = local.n
  name               = "${var.name}-workflow"
  assume_role_policy = data.aws_iam_policy_document.assume_states.json
}

data "aws_iam_policy_document" "workflow" {
  count = local.n
  statement {
    actions   = ["ecs:RunTask", "ecs:StopTask", "ecs:DescribeTasks"]
    resources = ["*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [module.compute[0].cluster_arn]
    }
  }
  statement {
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.worker[0].arn, aws_iam_role.task_execution[0].arn]
  }
  statement {
    actions   = ["events:PutTargets", "events:PutRule", "events:DescribeRule"]
    resources = ["arn:aws:events:${var.region}:*:rule/StepFunctionsGetEventsForECSTaskRule"]
  }
  statement {
    actions   = ["lambda:InvokeFunction"]
    resources = var.control_function_arn == "" ? ["arn:aws:lambda:${var.region}:*:function:${var.name}-control"] : [var.control_function_arn]
  }
  statement {
    actions = ["logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery",
    "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "workflow" {
  count  = local.n
  role   = aws_iam_role.workflow[0].id
  policy = data.aws_iam_policy_document.workflow[0].json
}
