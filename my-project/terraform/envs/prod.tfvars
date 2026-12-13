# Prod deployment (state: default workspace).
aws_region          = "us-east-1"
environment         = "prod"
owner               = "devops"
allowed_account_ids = ["888577056240"]

# GitHub deploys are off for prod until you set this (owner/name).
github_repo = ""
