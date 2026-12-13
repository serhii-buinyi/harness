# Dev deployment (state: "dev" workspace).
aws_region          = "us-east-1"
environment         = "dev"
owner               = "devops"
instance_type       = "t3.small" # cheaper for dev; OCR is slower
allowed_account_ids = ["356240508765"]

# GitHub repository allowed to deploy (owner/name); only its master branch can.
github_repo   = "serhii-buinyi/harness"
github_branch = "master"
# Owner/repo numeric IDs: GitHub sends them in the OIDC subject (owner@ID/name@ID).
github_repo_ids = "72278444/1495385690"
