# Private playback: CloudFront in front of the output bucket through Origin Access Control.
# Viewers need a signed cookie/URL (trusted key group); the bucket itself is never public.
variable "name" { type = string }
variable "output_bucket" { type = string }
variable "output_bucket_arn" { type = string }
variable "output_bucket_domain" { type = string }
variable "playback_public_key_pem" {
  type        = string
  description = "PEM public key whose private half signs playback grants (kept outside Terraform)."
}
variable "tags" {
  type    = map(string)
  default = {}
}

resource "aws_cloudfront_origin_access_control" "output" {
  name                              = "${var.name}-output"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

resource "aws_cloudfront_public_key" "playback" {
  name        = "${var.name}-playback"
  encoded_key = var.playback_public_key_pem
}

resource "aws_cloudfront_key_group" "playback" {
  name  = "${var.name}-playback"
  items = [aws_cloudfront_public_key.playback.id]
}

resource "aws_cloudfront_distribution" "playback" {
  enabled     = true
  comment     = "${var.name} private HLS playback"
  price_class = "PriceClass_100"
  origin {
    domain_name              = var.output_bucket_domain
    origin_id                = "output"
    origin_access_control_id = aws_cloudfront_origin_access_control.output.id
  }
  default_cache_behavior {
    target_origin_id       = "output"
    viewer_protocol_policy = "https-only"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    trusted_key_groups     = [aws_cloudfront_key_group.playback.id]
    cache_policy_id        = "658327ea-f89d-4fab-a63d-7e88639e58f6" # AWS managed CachingOptimized
  }
  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }
  viewer_certificate {
    cloudfront_default_certificate = true
  }
  tags = var.tags
}

data "aws_iam_policy_document" "output" {
  statement {
    actions   = ["s3:GetObject"]
    resources = ["${var.output_bucket_arn}/published/*"]
    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.playback.arn]
    }
  }
}

resource "aws_s3_bucket_policy" "output" {
  bucket = var.output_bucket
  policy = data.aws_iam_policy_document.output.json
}

output "domain_name" { value = aws_cloudfront_distribution.playback.domain_name }
