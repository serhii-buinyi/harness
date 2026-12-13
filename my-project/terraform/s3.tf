# Private bucket holding the project code archive the instance downloads at boot.

resource "aws_s3_bucket" "code" {
  bucket        = "${local.name}-code-${local.account_id}-${var.aws_region}"
  force_destroy = false
}

resource "aws_s3_bucket_ownership_controls" "code" {
  bucket = aws_s3_bucket.code.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "code" {
  bucket = aws_s3_bucket.code.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "code" {
  bucket = aws_s3_bucket.code.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "code" {
  bucket = aws_s3_bucket.code.id

  versioning_configuration {
    status = "Enabled"
  }
}

data "aws_iam_policy_document" "code_bucket" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.code.arn,
      "${aws_s3_bucket.code.arn}/*",
    ]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "code" {
  bucket = aws_s3_bucket.code.id
  policy = data.aws_iam_policy_document.code_bucket.json

  depends_on = [aws_s3_bucket_public_access_block.code]
}

# ---------------------------------------------------------------------------
# Code archive: the whole project minus infra, data, local envs and secrets.
# The zip is written under terraform/.build (gitignored, and excluded below).
# ---------------------------------------------------------------------------

data "archive_file" "code" {
  type        = "zip"
  source_dir  = "${path.module}/.."
  output_path = "${path.module}/.build/my-project.zip"

  excludes = [
    "terraform/**",
    "input/**",
    "output/**",
    "bot/.venv/**",
    ".claude/settings.local.json",
    ".env*",
    "**/.env*",
    "**/__pycache__/**",
    ".git/**",
    ".github/**",
  ]
}

resource "aws_s3_object" "code" {
  bucket      = aws_s3_bucket.code.id
  key         = "code/my-project.zip"
  source      = data.archive_file.code.output_path
  source_hash = data.archive_file.code.output_base64sha256
  etag        = data.archive_file.code.output_md5

  # Terraform uploads the first version only. After that GitHub Actions owns
  # this object (each push to master uploads a new, untagged version), so
  # Terraform must not overwrite it with the local copy or re-tag it.
  lifecycle {
    ignore_changes = [source, source_hash, etag, tags, tags_all]
  }

  depends_on = [
    aws_s3_bucket_server_side_encryption_configuration.code,
    aws_s3_bucket_ownership_controls.code,
  ]
}
