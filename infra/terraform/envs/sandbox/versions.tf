terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.60"
    }
  }
  # State stays local on purpose for a disposable sandbox. Use a remote backend
  # (S3 + DynamoDB lock) before anyone else shares this environment.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = local.tags
  }
}
