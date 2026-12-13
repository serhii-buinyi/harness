# Terraform from GitHub Actions (.github/workflows/deploy.yml, jobs infra-plan
# and infra-apply). Two roles, both GitHub OIDC, no stored keys:
#
# - plan:  read-only. Assumable by runs on the deploy branch. Runs
#          `terraform plan -lock=false`, so it never writes state.
# - apply: can change this account's infrastructure. Assumable ONLY by jobs
#          running in the GitHub environment var.github_infra_environment, which
#          must require a reviewer: a person approves each apply after reading
#          the plan. Without that protection rule anyone who can push to the
#          branch can change the infrastructure.
#
# The apply role can manage IAM roles and policies named "<project>-<env>-*",
# including its own, so treat approval of an apply as an admin action in this
# account. Both roles are created by the first, local `terraform apply`.

locals {
  github_infra_environment = var.github_infra_environment != "" ? var.github_infra_environment : "${var.environment}-infra"
  github_infra_subjects    = [for p in local.github_repo_prefixes : "${p}:environment:${local.github_infra_environment}"]
}

data "aws_iam_policy_document" "github_tf_plan_assume" {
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

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = local.github_subjects
    }
  }
}

resource "aws_iam_role" "github_tf_plan" {
  count                = local.github_enabled ? 1 : 0
  name                 = "${local.name}-github-tf-plan"
  assume_role_policy   = data.aws_iam_policy_document.github_tf_plan_assume[0].json
  max_session_duration = 3600
}

resource "aws_iam_role_policy_attachment" "github_tf_plan_readonly" {
  count      = local.github_enabled ? 1 : 0
  role       = aws_iam_role.github_tf_plan[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/ReadOnlyAccess"
}

data "aws_iam_policy_document" "github_tf_apply_assume" {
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

    # Only jobs in the protected GitHub environment (not any branch push).
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = local.github_infra_subjects
    }
  }
}

resource "aws_iam_role" "github_tf_apply" {
  count                = local.github_enabled ? 1 : 0
  name                 = "${local.name}-github-tf-apply"
  assume_role_policy   = data.aws_iam_policy_document.github_tf_apply_assume[0].json
  max_session_duration = 3600
}

# Everything except IAM, Organizations and account settings (EC2, S3 incl. the
# state bucket, SSM, KMS reads, ...).
resource "aws_iam_role_policy_attachment" "github_tf_apply_poweruser" {
  count      = local.github_enabled ? 1 : 0
  role       = aws_iam_role.github_tf_apply[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/PowerUserAccess"
}

# IAM only for this project's environment, plus the GitHub OIDC provider.
data "aws_iam_policy_document" "github_tf_apply_iam" {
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

resource "aws_iam_role_policy" "github_tf_apply_iam" {
  count  = local.github_enabled ? 1 : 0
  name   = "${local.name}-github-tf-apply-iam"
  role   = aws_iam_role.github_tf_apply[0].id
  policy = data.aws_iam_policy_document.github_tf_apply_iam[0].json
}
