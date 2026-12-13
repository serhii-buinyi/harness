variable "aws_region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-east-1"
}

variable "project" {
  description = "Project name, used in resource names and the Project tag."
  type        = string
  default     = "pdf-agent"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,30}$", var.project))
    error_message = "project must be 2-31 chars of lowercase letters, digits and hyphens (it is used in the S3 bucket name)."
  }
}

variable "environment" {
  description = "Environment name, used in resource names and the Environment tag."
  type        = string
  default     = "prod"

  validation {
    condition     = can(regex("^[a-z0-9-]{1,10}$", var.environment))
    error_message = "environment must be 1-10 chars of lowercase letters, digits and hyphens."
  }
}

variable "owner" {
  description = "Owner tag value (person or team responsible for these resources)."
  type        = string

  validation {
    condition     = length(trimspace(var.owner)) > 0
    error_message = "owner must not be empty."
  }
}

variable "instance_type" {
  description = "EC2 instance type for the bot host."
  type        = string
  default     = "t3.medium"
}

variable "root_volume_gb" {
  description = "Size of the encrypted gp3 root volume in GiB."
  type        = number
  default     = 30

  validation {
    condition     = var.root_volume_gb >= 10 && var.root_volume_gb <= 500
    error_message = "root_volume_gb must be between 10 and 500."
  }
}

variable "ssm_param_prefix" {
  description = "SSM Parameter Store path prefix holding the bot's parameters (created manually, never by Terraform)."
  type        = string
  default     = "/pdf-agent"

  validation {
    condition     = can(regex("^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", var.ssm_param_prefix))
    error_message = "ssm_param_prefix must start with '/' and must not end with '/', e.g. /pdf-agent."
  }
}

variable "tesseract_langs" {
  description = "Tesseract language codes to install as apt packages tesseract-ocr-<lang> (underscores become hyphens, e.g. chi_sim -> tesseract-ocr-chi-sim)."
  type        = list(string)
  default     = ["ukr", "rus"]

  validation {
    condition     = alltrue([for l in var.tesseract_langs : can(regex("^[a-z_]+$", l))])
    error_message = "tesseract_langs entries must be lowercase tesseract codes such as ukr, rus, eng, chi_sim."
  }
}

variable "allowed_account_ids" {
  description = "AWS account IDs this environment may deploy to. Terraform refuses to run against any other account."
  type        = list(string)
  default     = []
}

variable "github_repo" {
  description = "GitHub repository allowed to deploy, as owner/name (e.g. sergey/pdf-agent). Empty = no GitHub deploy role."
  type        = string
  default     = ""

  validation {
    condition     = var.github_repo == "" || can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repo))
    error_message = "github_repo must look like owner/name."
  }
}

variable "github_repo_ids" {
  description = <<-EOT
    Numeric GitHub IDs of the repository owner and the repository, as "OWNER_ID/REPO_ID"
    (e.g. "72278444/1495385690"). GitHub can put them in the OIDC subject
    ("repo:owner@OWNER_ID/name@REPO_ID:ref:..."); the deploy role only trusts that form when
    this is set. Find them in a refused AssumeRoleWithWebIdentity event in CloudTrail, or:
    gh api repos/OWNER/NAME --jq '"\(.owner.id)/\(.id)"'
  EOT
  type        = string
  default     = ""

  validation {
    condition     = var.github_repo_ids == "" || can(regex("^[0-9]+/[0-9]+$", var.github_repo_ids))
    error_message = "github_repo_ids must look like OWNER_ID/REPO_ID (two numbers)."
  }
}

variable "github_branch" {
  description = "The only branch whose workflow runs may deploy."
  type        = string
  default     = "master"
}

variable "github_infra_environment" {
  description = "GitHub environment that gates Terraform apply from Actions (give it required reviewers). Empty = \"<environment>-infra\"."
  type        = string
  default     = ""
}

variable "github_oidc_provider_arn" {
  description = "ARN of an existing GitHub OIDC provider in this account (there can be only one). Empty = create it."
  type        = string
  default     = ""
}
