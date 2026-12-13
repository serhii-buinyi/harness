locals {
  name = "${var.project}-${var.environment}"

  common_tags = {
    Owner       = var.owner
    Environment = var.environment
    Project     = var.project
  }

  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition

  # Where the project lives on the instance. The bot runs with cwd = this dir.
  app_home    = "/var/lib/pdf-agent"        # agent user home: the only place it may write besides input/ and output/
  project_dir = "/opt/pdf-agent/my-project" # root-owned, read-only to the agent user
  venv_dir    = "/opt/pdf-agent/venv"

  tesseract_packages = [for l in var.tesseract_langs : "tesseract-ocr-${replace(l, "_", "-")}"]
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# ---------------------------------------------------------------------------
# Network: default VPC, one default subnet, public IP for outbound traffic only.
# A public IP avoids NAT gateway cost; the security group allows no ingress.
# ---------------------------------------------------------------------------

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

resource "aws_security_group" "bot" {
  name        = "${local.name}-bot"
  description = "Telegram bot host: no ingress, HTTPS/HTTP egress only"
  vpc_id      = data.aws_vpc.default.id

  tags = {
    Name = "${local.name}-bot"
  }
}

# No ingress rules on purpose: access is via SSM Session Manager.
# Amazon-provided DNS (VPC resolver) and time sync are not filtered by security groups.

resource "aws_vpc_security_group_egress_rule" "https" {
  security_group_id = aws_security_group.bot.id
  description       = "HTTPS: Telegram, Anthropic, SSM, S3, PyPI, AWS CLI, Claude installer"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "http" {
  security_group_id = aws_security_group.bot.id
  description       = "HTTP: Ubuntu apt mirrors"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
  cidr_ipv4         = "0.0.0.0/0"
}

# ---------------------------------------------------------------------------
# AMI: latest Ubuntu 24.04 LTS (noble) amd64 from Canonical.
# ---------------------------------------------------------------------------

data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }

  filter {
    name   = "architecture"
    values = ["x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# ---------------------------------------------------------------------------
# Instance
#
# On/off switch: SSM parameter <ssm_param_prefix>/switches/server = "off"
# removes the instance (its disk and data go with it); "on" or no parameter
# keeps it. Set by the manual GitHub workflow "Bot server on/off"
# (.github/workflows/server.yml), so pushes to master don't recreate a server
# that was turned off. Everything else (buckets, roles, state) stays.
# ---------------------------------------------------------------------------

data "aws_ssm_parameters_by_path" "switches" {
  path            = "${var.ssm_param_prefix}/switches"
  with_decryption = false
}

locals {
  # The provider marks every by-path value sensitive; the switch is a plain
  # "on"/"off", and outputs depend on it, so drop the marking.
  server_switch = nonsensitive(try(
    data.aws_ssm_parameters_by_path.switches.values[index(data.aws_ssm_parameters_by_path.switches.names, "${var.ssm_param_prefix}/switches/server")],
    "on",
  ))
  server_enabled = lower(trimspace(local.server_switch)) != "off"
}

moved {
  from = aws_instance.bot
  to   = aws_instance.bot[0]
}

resource "aws_instance" "bot" {
  count = local.server_enabled ? 1 : 0

  ami                         = data.aws_ami.ubuntu.id
  instance_type               = var.instance_type
  subnet_id                   = sort(data.aws_subnets.default.ids)[0]
  vpc_security_group_ids      = [aws_security_group.bot.id]
  associate_public_ip_address = true
  iam_instance_profile        = aws_iam_instance_profile.bot.name
  # No key_name: there is no SSH. Use `aws ssm start-session`.

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true

    tags = merge(local.common_tags, {
      Name = "${local.name}-bot-root"
    })
  }

  # Code changes are deployed in place by GitHub Actions (pdf-agent-deploy over
  # SSM), so they don't replace the instance. Only changes to the provisioning
  # script itself (user_data) replace it; a new instance installs the latest
  # code from S3 on boot.
  user_data_replace_on_change = true
  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    aws_region         = var.aws_region
    bucket             = aws_s3_bucket.code.bucket
    code_key           = aws_s3_object.code.key
    ssm_param_prefix   = var.ssm_param_prefix
    tesseract_packages = join(" ", local.tesseract_packages)
    app_home           = local.app_home
    project_dir        = local.project_dir
    venv_dir           = local.venv_dir
  })

  tags = {
    Name = "${local.name}-bot"
  }

  lifecycle {
    precondition {
      condition     = (terraform.workspace == "default" ? "prod" : terraform.workspace) == var.environment
      error_message = "Workspace/environment mismatch: select the matching workspace (prod = default, dev = dev) or use the matching envs/<env>.tfvars."
    }

    # Canonical publishes new AMIs often; without this every new image would
    # replace the instance on the next apply. The AMI is picked at creation;
    # to move to a newer image, run: terraform apply -replace='aws_instance.bot[0]'
    ignore_changes = [ami]
  }

  # The code object and IAM permissions must exist before the instance boots.
  depends_on = [
    aws_s3_object.code,
    aws_iam_role_policy.bot,
    aws_iam_role_policy_attachment.ssm_core,
  ]
}
