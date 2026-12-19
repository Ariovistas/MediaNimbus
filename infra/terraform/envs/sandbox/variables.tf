variable "deploy" {
  type        = bool
  default     = false
  description = "Safety switch. Nothing is created unless this is set to true on purpose (plan shows zero resources by default)."
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  type    = string
  default = "medianimbus-sbx"
  validation {
    condition     = can(regex("^[a-z0-9-]{3,24}$", var.name))
    error_message = "name must be 3-24 lowercase letters, digits or hyphens."
  }
}

variable "worker_image" {
  type    = string
  default = "public.ecr.aws/example/medianimbus-worker:1.0.0"
}

variable "intake_lambda_zip" {
  type    = string
  default = "../../../../dist/intake-lambda.zip"
}

variable "control_function_arn" {
  type        = string
  default     = ""
  description = "ARN of the control-plane Lambda (claim/settle/fail). Not part of this repository yet."
}

variable "private_subnets" {
  type    = list(string)
  default = []
}

variable "playback_public_key_pem" {
  type    = string
  default = ""
}

variable "alarm_email" {
  type    = string
  default = "alerts@example.com"
}

variable "monthly_limit_usd" {
  type    = number
  default = 5
}
