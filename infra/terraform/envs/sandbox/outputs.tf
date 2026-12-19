output "deployed" { value = var.deploy }
output "input_bucket" { value = var.deploy ? module.storage[0].input_bucket : null }
output "playback_domain" { value = var.deploy ? module.cdn[0].domain_name : null }
output "token_issuer" { value = var.deploy ? module.identity[0].issuer : null }
output "state_machine_arn" { value = var.deploy ? module.workflow[0].state_machine_arn : null }
