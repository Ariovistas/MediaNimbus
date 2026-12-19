# AWS deployment runbook (written, never applied)

Everything in this repository runs locally and nothing in it has been deployed. This page explains how the local
pieces map to the plan's AWS design and how the included Terraform would be used, by someone with their own AWS
account, after a cost review. **Following it creates billable resources.**

## What is included

| Path | Contents |
| --- | --- |
| `infra/terraform/modules/storage` | Private, versioned, encrypted input and output buckets with public access blocked and lifecycle rules |
| `infra/terraform/modules/intake` | SQS queue with a DLQ, the intake Lambda (`adapters/lambda_intake.py`) with partial batch failures, S3 notifications |
| `infra/terraform/modules/workflow` | Step Functions Standard state machine from `infra/stepfunctions/media-job.asl.json` |
| `infra/terraform/modules/compute` | ECS cluster and Fargate task definition for the worker (no inbound ports) |
| `infra/terraform/modules/cdn` | CloudFront with Origin Access Control, HTTPS only, a trusted key group for signed URLs |
| `infra/terraform/modules/identity` | Cognito user pool and app client (JWT issuer for the API) |
| `infra/terraform/modules/observability` | SNS alarm topic with alarms on the DLQ, failed executions and intake errors |
| `infra/terraform/modules/budget` | AWS Budgets monthly limit with an email alert |
| `infra/terraform/envs/sandbox` | Wires the modules together; IAM roles per component; `deploy = false` by default |

Every module is count-gated on `deploy`, so with the default nothing is created. `scripts/check_iac.py` (run in CI
and by the tests) checks the code statically: no account ids or access keys, no `s3:*` grants, encryption and public
access blocks on every bucket, a DLQ for every queue, log retention, HTTPS-only CDN and a budget.

## Local piece to AWS piece

| Local | AWS (plan) |
| --- | --- |
| Source versions on disk or MinIO | Versioned S3 input bucket; the browser uploads with a presigned PUT and a checksum |
| `medianimbus events` replay | S3 notifications to SQS, the intake Lambda, the same dedupe rules |
| SQLite store with fences and outbox | DynamoDB with conditional writes on revision and fence (adapter not built yet) |
| `LocalWorkflowEngine` named executions | Step Functions Standard, execution name `MN-<jobhash>-<attempt>` |
| Worker subprocess | ECS Fargate one-shot task with the pinned FFmpeg image |
| HMAC grants at `/play/` | CloudFront signed URLs or cookies scoped to the bundle path |
| Local JWT issuer | Cognito user pool, API Gateway JWT authorizer |
| Ledger caps and kill switch | Same rule in the API, plus the AWS Budgets alert |

## Before anything is applied

1. Use a separate sandbox account. Set a billing alarm in the console first.
2. Recheck every rate in `src/medianimbus/ratecards/aws-us-east-1-illustrative.json` against current AWS pricing,
   update `as_of`, and set `MEDIANIMBUS_BUDGET_CAP` and `monthly_limit_usd` to what you are willing to spend.
3. Build and push the worker image (the repository's `Dockerfile`), record its digest, and check FFmpeg's license
   obligations for the build you ship.
4. Package the intake Lambda (`src/medianimbus/adapters/lambda_intake.py` with the package) as a zip.

## Plan, apply, verify, tear down

```bash
cd infra/terraform/envs/sandbox
cp terraform.tfvars.example terraform.tfvars    # git-ignored; set region, name, alarm email, subnets, image, zip
terraform init
terraform validate
terraform plan -out sandbox.plan                # with deploy = false this plans nothing; read it anyway
# set deploy = true in terraform.tfvars only after reviewing the plan and the costs
terraform plan -out sandbox.plan
terraform apply sandbox.plan
```

Then run one approved job end to end, replay a duplicate notification, cancel one job mid-encode, and compare the
ledger with the bill a day later. Tear everything down when finished:

```bash
aws s3 rm s3://<name>-input --recursive    # versioned buckets also need their old versions and delete markers removed
aws s3 rm s3://<name>-output --recursive
terraform destroy
```

Keep the receipt: the plan output, the job's evidence export (`medianimbus evidence <job_id>`), and the bill.

## What a local run does not prove

The plan is explicit that local runs prove the workflow, not AWS behaviour: SQS redelivery timing, Step Functions
name reuse, Fargate start latency, CloudFront cache lifetimes after a delete, Transcribe accuracy and real bills all
need a real cloud run.
