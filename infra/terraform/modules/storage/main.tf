# Input (versioned, private) and output (private, CDN-only) buckets.
variable "name" { type = string }
variable "input_expire_days" {
  type    = number
  default = 1
}
variable "output_expire_days" {
  type    = number
  default = 7
}
variable "tags" {
  type    = map(string)
  default = {}
}

resource "aws_s3_bucket" "input" {
  bucket        = "${var.name}-input"
  force_destroy = true
  tags          = var.tags
}

resource "aws_s3_bucket_versioning" "input" {
  bucket = aws_s3_bucket.input.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket" "output" {
  bucket        = "${var.name}-output"
  force_destroy = true
  tags          = var.tags
}

resource "aws_s3_bucket_server_side_encryption_configuration" "input" {
  bucket = aws_s3_bucket.input.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "output" {
  bucket = aws_s3_bucket.output.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "input" {
  bucket                  = aws_s3_bucket.input.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_public_access_block" "output" {
  bucket                  = aws_s3_bucket.output.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "input" {
  bucket = aws_s3_bucket.input.id
  rule {
    id     = "expire-sources"
    status = "Enabled"
    filter {
      prefix = "input/"
    }
    expiration {
      days = var.input_expire_days
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "output" {
  bucket = aws_s3_bucket.output.id
  rule {
    id     = "expire-staging"
    status = "Enabled"
    filter {
      prefix = "staging/"
    }
    expiration {
      days = 1
    }
  }
  rule {
    id     = "expire-published"
    status = "Enabled"
    filter {
      prefix = "published/"
    }
    expiration {
      days = var.output_expire_days
    }
  }
}

output "input_bucket" { value = aws_s3_bucket.input.id }
output "input_bucket_arn" { value = aws_s3_bucket.input.arn }
output "output_bucket" { value = aws_s3_bucket.output.id }
output "output_bucket_arn" { value = aws_s3_bucket.output.arn }
output "output_bucket_domain" { value = aws_s3_bucket.output.bucket_regional_domain_name }
