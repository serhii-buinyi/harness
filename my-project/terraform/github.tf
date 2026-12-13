# GitHub Actions: one role (vars.AWS_DEPLOY_ROLE_ARN) that only workflow runs of
# one repository's one branch can assume (GitHub OIDC, no long-lived AWS keys).
# It runs Terraform plan/apply and the code deploy, so it can change this
# account's infrastructure: everything except IAM, plus IAM for roles and
# policies named "<project>-<env>-*" (its own included). Anyone who can push to
# that branch can therefore change the infrastructure; protect the branch.

locals {
  github_enabled = var.github_repo != ""
  # GitHub sends the OIDC subject either by name or with immutable IDs
  # (owner@ID/name@ID); the ID form is trusted only for the pinned IDs.
  github_repo_prefixes = concat(
    ["repo:${var.github_repo}"],
    var.github_repo_ids == "" ? [] : [format("repo:%s@%s/%s@%s",
      split("/", var.github_repo)[0], split("/", var.github_repo_ids)[0],
    split("/", var.github_repo)[1], split("/", var.github_repo_ids)[1])],
  )
  github_subjects = [for p in local.github_repo_prefixes : "${p}:ref:refs/heads/${var.github_branch}"]
  github_oidc_arn = local.github_enabled ? (
    var.github_oidc_provider_arn != "" ? var.github_oidc_provider_arn : aws_iam_openid_connect_provider.github[0].arn
  ) : ""
}

resource "aws_iam_openid_connect_provider" "github" {
  count           = local.github_enabled && var.github_oidc_provider_arn == "" ? 1 : 0
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = ["6938fd4d98bab03faadb97b34396831e3780aea1", "1c58a3a8518e8759bf075b76b750d4f2df264fcd"]
}

data "aws_iam_policy_document" "github_assume" {
  count = local.github_enabled ? 1 : 0

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.github_oidc_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    # Only runs on this exact branch of this exact repository.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = local.github_subjects
    }
  }
}

resource "aws_iam_role" "github_deploy" {
  count                = local.github_enabled ? 1 : 0
  name                 = "${local.name}-github-deploy"
  assume_role_policy   = data.aws_iam_policy_document.github_assume[0].json
  max_session_duration = 3600
}

resource "aws_ssm_document" "deploy" {
  name            = "${local.name}-deploy"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Deploy the pdf-agent code version from S3 and restart the bot (rolls back if it fails to start)."
    parameters = {
      version = {
        type           = "String"
        description    = "S3 object version id of code/my-project.zip (empty = latest)."
        default        = ""
        allowedPattern = "^[A-Za-z0-9._-]{0,256}$"
      }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "deploy"
      inputs = {
        timeoutSeconds = "900"
        runCommand     = ["/usr/local/sbin/pdf-agent-deploy '{{ version }}'"]
      }
    }]
  })
}

# Terraform manages EC2, S3 (incl. the state bucket), SSM, ...: PowerUserAccess
# is everything except IAM, Organizations and account settings.
resource "aws_iam_role_policy_attachment" "github_deploy_poweruser" {
  count      = local.github_enabled ? 1 : 0
  role       = aws_iam_role.github_deploy[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/PowerUserAccess"
}

# IAM only for this project's environment, plus the GitHub OIDC provider.
data "aws_iam_policy_document" "github_deploy" {
  count = local.github_enabled ? 1 : 0

  statement {
    sid     = "ManageThisEnvironmentsIam"
    actions = ["iam:*"]
    resources = [
      "arn:${local.partition}:iam::${local.account_id}:role/${local.name}-*",
      "arn:${local.partition}:iam::${local.account_id}:instance-profile/${local.name}-*",
      "arn:${local.partition}:iam::${local.account_id}:oidc-provider/token.actions.githubusercontent.com",
    ]
  }

  statement {
    sid       = "ReadIam"
    actions   = ["iam:Get*", "iam:List*"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "github_deploy" {
  count  = local.github_enabled ? 1 : 0
  name   = "${local.name}-github-deploy"
  role   = aws_iam_role.github_deploy[0].id
  policy = data.aws_iam_policy_document.github_deploy[0].json
}
