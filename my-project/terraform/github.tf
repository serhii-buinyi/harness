# GitHub Actions deploys: a role that only the workflow runs of one repository's
# one branch can assume (GitHub OIDC, no long-lived AWS keys). It may only
# upload the code zip and run the deploy document on this environment's bot.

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

data "aws_iam_policy_document" "github_deploy" {
  count = local.github_enabled ? 1 : 0

  statement {
    sid       = "UploadCode"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.code.arn}/${aws_s3_object.code.key}"]
  }

  statement {
    sid       = "RunDeployDocument"
    actions   = ["ssm:SendCommand"]
    resources = [aws_ssm_document.deploy.arn]
  }

  # Only on this environment's bot instance (matched by its tags).
  statement {
    sid       = "OnThisBotOnly"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:${local.partition}:ec2:${var.aws_region}:${local.account_id}:instance/*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/Project"
      values   = [var.project]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/Environment"
      values   = [var.environment]
    }
  }

  statement {
    sid       = "ReadDeployResults"
    actions   = ["ssm:ListCommandInvocations", "ssm:GetCommandInvocation", "ssm:ListCommands", "ssm:DescribeInstanceInformation", "ec2:DescribeInstances"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "github_deploy" {
  count  = local.github_enabled ? 1 : 0
  name   = "${local.name}-github-deploy"
  role   = aws_iam_role.github_deploy[0].id
  policy = data.aws_iam_policy_document.github_deploy[0].json
}
