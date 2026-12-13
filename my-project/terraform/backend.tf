# Remote state in S3 with native locking (use_lockfile, Terraform >= 1.10).
# Settings that differ per account live in a backend file, not here:
#
#   cp backend.s3.tfbackend.example backend.s3.tfbackend   # then fill it in
#   terraform init -backend-config=backend.s3.tfbackend -migrate-state
#
# The state bucket is created once by hand (see the example file): it can't be
# managed by the configuration whose state it holds. Workspaces (dev) are stored
# under env:/<workspace>/ in the same bucket.
terraform {
  backend "s3" {}
}
