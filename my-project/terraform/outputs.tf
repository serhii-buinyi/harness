output "instance_id" {
  description = "ID of the bot EC2 instance; empty while the server is switched off."
  value       = try(aws_instance.bot[0].id, "")
}

output "ssm_start_session" {
  description = "Open a shell on the instance via Session Manager (needs the session-manager-plugin locally)."
  value       = local.server_enabled ? "aws ssm start-session --region ${var.aws_region} --target ${aws_instance.bot[0].id}" : "The server is off (switches/server = off)."
}

output "logs_hint" {
  description = "Run inside the SSM session to follow bot logs; provisioning logs are in /var/log/user-data.log."
  value       = "sudo journalctl -u pdf-agent -f    # provisioning: sudo tail -f /var/log/user-data.log   # after changing SSM values: sudo systemctl restart pdf-agent-secrets pdf-agent"
}

output "code_bucket" {
  description = "S3 bucket holding the code archive."
  value       = aws_s3_bucket.code.bucket
}

output "ssm_put_parameter_commands" {
  description = "Create these parameters by hand BEFORE the first apply. Replace the placeholders; values never enter Terraform state."
  value = [
    "aws ssm put-parameter --region ${var.aws_region} --name '${var.ssm_param_prefix}/telegram_bot_token' --type SecureString --value 'REPLACE_WITH_TELEGRAM_BOT_TOKEN' --overwrite",
    "aws ssm put-parameter --region ${var.aws_region} --name '${var.ssm_param_prefix}/anthropic_api_key' --type SecureString --value 'REPLACE_WITH_ANTHROPIC_API_KEY' --overwrite",
    "aws ssm put-parameter --region ${var.aws_region} --name '${var.ssm_param_prefix}/allowed_user_ids' --type String --value '111111111,222222222' --overwrite",
  ]
}

output "github_variables" {
  description = "Repository variables for .github/workflows/deploy.yml. Set them with these commands (gh CLI), or in GitHub: Settings > Secrets and variables > Actions > Variables. Everything else the workflow reads from these outputs."
  value = local.github_enabled ? [
    "gh variable set AWS_DEPLOY_ROLE_ARN --body '${aws_iam_role.github_deploy[0].arn}'",
    "gh variable set AWS_REGION --body '${var.aws_region}'",
    "gh variable set TF_ENVIRONMENT --body '${var.environment}'   # optional, default dev",
  ] : ["Set github_repo in envs/<env>.tfvars to enable GitHub deploys."]
}

output "deploy_document" {
  description = "SSM document that deploys a code version on the bot (used by the GitHub deploy job)."
  value       = aws_ssm_document.deploy.name
}

output "server_enabled" {
  description = "Whether the bot server exists (SSM switch <prefix>/switches/server)."
  value       = local.server_enabled
}
