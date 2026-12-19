# Cognito user pool: issues the access tokens the API checks (issuer, audience, token_use, scopes).
variable "name" { type = string }
variable "callback_urls" {
  type    = list(string)
  default = ["http://localhost:8000/"]
}
variable "tags" {
  type    = map(string)
  default = {}
}

resource "aws_cognito_user_pool" "this" {
  name                     = "${var.name}-users"
  auto_verified_attributes = ["email"]
  mfa_configuration        = "OPTIONAL"
  software_token_mfa_configuration {
    enabled = true
  }
  password_policy {
    minimum_length    = 12
    require_lowercase = true
    require_uppercase = true
    require_numbers   = true
    require_symbols   = false
  }
  admin_create_user_config {
    allow_admin_create_user_only = true
  }
  tags = var.tags
}

resource "aws_cognito_resource_server" "media" {
  identifier   = "media"
  name         = "${var.name}-media"
  user_pool_id = aws_cognito_user_pool.this.id
  scope {
    scope_name        = "read"
    scope_description = "Read own jobs, captions and playback grants"
  }
  scope {
    scope_name        = "write"
    scope_description = "Upload, cancel, retry, edit captions and delete own jobs"
  }
}

resource "aws_cognito_user_pool_client" "web" {
  name                                 = "${var.name}-web"
  user_pool_id                         = aws_cognito_user_pool.this.id
  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "media/read", "media/write"]
  callback_urls                        = var.callback_urls
  supported_identity_providers         = ["COGNITO"]
  access_token_validity                = 60
  id_token_validity                    = 60
  refresh_token_validity               = 1
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }
  prevent_user_existence_errors = "ENABLED"
}

output "issuer" { value = "https://${aws_cognito_user_pool.this.endpoint}" }
output "client_id" { value = aws_cognito_user_pool_client.web.id }
