# Remote state in S3 with native locking (use_lockfile, Terraform >= 1.10).
# Each environment has its own bucket in its own AWS account; the settings are
# in envs/<env>.s3.tfbackend:
#
#   AWS_PROFILE=sergey-dev terraform init -reconfigure -backend-config=envs/dev.s3.tfbackend
#   terraform workspace select dev            # prod: default
#
# Switching environment = init -reconfigure with the other file.
#
# The state buckets are created once with the AWS CLI (a configuration can't
# manage the bucket that holds its own state): versioning on, public access
# blocked, SSE-S3, TLS-only bucket policy, noncurrent versions expire after 90
# days. See the dev bucket pdf-agent-tfstate-356240508765-us-east-1 for the
# reference settings.
terraform {
  backend "s3" {}
}
